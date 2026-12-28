// SPDX-License-Identifier: AGPL-3.0-only

// Settings ▸ Connections in the apps, and Settings ▸ Secrets on a server without the web panel (a server made by the
// setup page): what `./install module add`, `./install module login` and `./install secret` do, without a terminal.
//
// This server checks who asks (the owner's signed-in device; for a key, also that device's signature: secrets.js) and
// carries the request to the stack's connector (scripts/connector.py, service suslik-connect), which alone writes
// secrets.env and starts containers. Values (a key, a token, a password, Google's code) pass through once: never
// logged, kept or answered back. Contract: docs/API.md "Connections".
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { ADDON_SAMPLE_RE } from './connector-def.js';
import { keyId, destHead } from './secrets.js';
import { messagePage } from './pair-page.js';
import { aiAccount } from './ai-control.js';
import { shapeOverview, shapeCopy, shapeExtension } from './extensions.js';
import { runEndFields } from './action-outcome.js';
import { outcomeFields, shapeOutcome } from './action-outcome.js';

export class ConnectError extends Error {
  constructor (status, code, message, extra = {}) { super(message); this.status = status; this.code = code; this.extra = extra; }
}

// Each connection: what the apps show, how it connects, the module behind it, the keys it needs first, and the
// fields its sign-in takes (`start`) and waits for (`input`). The ids and field names are the API (docs/API.md).
const SPEC = {
  google: {
    title: 'Gmail and Calendar', blurb: 'Your mail and calendar, read through your own Google app', kind: 'signin', module: 'gmail',
    needs: ['GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET'], needsText: 'Needs your Google OAuth client (Settings ▸ Secrets)',
    start: ['label', 'redirectUri'], input: [['state', 'code']],
  },
  whatsapp: {
    title: 'WhatsApp', kind: 'signin', module: 'whatsapp',
    blurb: "Import your WhatsApp chats from your Google Drive backup into Suslik's memory. Needs your backup's 64-character key and a Google sign-in; nothing is sent to WhatsApp.",
    needs: ['WHATSAPP_DECRYPTION_KEY'], needsText: "Needs your backup's 64-character key",
    start: ['email', 'numbers', 'number'], input: [['token']],
  },
  telegram: {
    title: 'Telegram account', kind: 'signin', module: 'telegram',
    blurb: "Import your Telegram chats into Suslik's memory. Suslik signs in as one more device on your account; you can remove it anytime in Telegram ▸ Settings ▸ Devices.",
    needs: [], start: [], input: [['password']],
  },
  bot: { title: 'Telegram bot', blurb: 'Talk to the assistant in Telegram too', kind: 'token', module: null, needs: [], start: ['token'], input: null },
  meetings: {
    title: 'Meeting notes', blurb: 'Recordings turned into notes with who said what', kind: 'toggle', module: 'meetings',
    needs: ['ELEVENLABS_API_KEY', 'ANTHROPIC_API_KEY'], needsText: 'Needs an ElevenLabs and an Anthropic key (Settings ▸ Secrets)',
    start: null, input: null,
  },
  tailnet: { title: 'Tailscale', blurb: 'The assistant browses through a computer of yours', kind: 'toggle', module: 'tailnet', needs: [], start: [], input: null },
};
export const CONNECTIONS = Object.keys(SPEC);
const TITLE = Object.fromEntries(CONNECTIONS.map((id) => [id, SPEC[id].title]));
const MODULE = Object.fromEntries(CONNECTIONS.filter((id) => SPEC[id].module).map((id) => [id, SPEC[id].module]));
const NEEDS = Object.fromEntries(CONNECTIONS.map((id) => [id, SPEC[id].needs]));
const NEEDS_TEXT = Object.fromEntries(CONNECTIONS.map((id) => [id, SPEC[id].needsText || '']));
const LOGIN_STATES = new Set(['starting', 'open_url', 'qr', 'password', 'waiting', 'done', 'failed', 'cancelled']);
// The backup key's two signed changes (scripts/backup_page.py): no arguments, so nothing of the key or of what the owner
// types back is in what a host keeps. The export's answer goes only to the device that signed (secrets.js).
export const KEY_OPS = new Set(['backup.key.export', 'backup.key.confirm']);
// Where backups go (scripts/backup_dest.py, the Backups page's "Change where backups go"): the host checks the bucket's
// endpoint, name and access key id, signed; the secret key travels beside the signed request (its sha256 inside), as a
// pasted connector token does, and only to the connector, which checks the bucket from the server before it changes anything.
export const DEST_OP = 'backup.destination';
const DEST_HOST = /^(?=.{3,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;
const DEST_BUCKET = /^$|^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$/;
const DEST_ACCESS = /^[A-Za-z0-9_.:/+=-]{4,256}$/;
const DEST_SECRET = /^[A-Za-z0-9_.:/+=-]{8,512}$/;
const DEST_TIMEOUT_MS = 120_000;      // the connector writes, reads back and deletes a test object first
// A copy of the backup, the backup-copy recipe's setup (scripts/copies_page.py): on {id, head}, the connector's signed
// route (/v1/backup/copies/:id/signed/on), which no route of this server reaches without the owner's signature. Pausing
// is signed too (backup.copy.pause: it lowers protection, the recipe's one exception); removing is connector.delete.
export const COPY_OPS = new Set(['backup.copy.on', 'backup.copy.pause']);
const COPY_ID = /^my-copy-[a-z]+(-[2-9])?$/;
const COPY_HEAD = /^[a-f0-9]{12}$/;
const CONNECTOR_OPS = new Set(['connector.approve', 'connector.on', 'connector.delete', 'addon.rollback', ...KEY_OPS, DEST_OP, ...COPY_OPS]);
const BACKUP_KEY = /^[\x20-\x7e]{1,4096}$/;
const EXPORT_REQUEST = /^[a-f0-9]{16,32}$/;      // a signed change's id (scripts/backup_key.py REQUEST)
const DIGEST = /^[a-f0-9]{64}$/;
const KEY = /^[A-Z][A-Z0-9_]{0,99}$/;
const HTTPS = /^https:\/\/[^\s]+$/;
// Telegram's login link (the QR code's text): opened on the device Telegram runs on, it asks to log the server in
const TG_LOGIN = /^tg:\/\/login\?token=[A-Za-z0-9_=-]{8,512}$/;
const HISTORY_STATES = new Set(['importing', 'done', 'failed']);
// Telegram signed the server out (the backup saw AUTH_KEY_UNREGISTERED or the like; scripts/connector.py state()):
// the daily backup takes nothing until he signs in again, so the connection says so instead of "Connected".
const TELEGRAM_SIGNED_OUT = 'Telegram signed Suslik out of your account, so the daily backup has stopped. Sign in again';
const telegramSignedOut = (st) => !!st.telegram?.signedOut && typeof st.telegram.signedOut === 'object';
const FINAL = new Set(['done', 'failed', 'cancelled']);
// `outcome`: the first import's own (action-outcome.js): done means the history is backed up on the server
const historyOf = (state, message, at = 0, outcome = null) => ({ state, message: String(message || ''), at: Number(at) || 0, outcome: shapeOutcome(outcome) });

/** The connector's internal API (scripts/connector.py). */
export class ConnectClient {
  constructor ({ url, tokenFile, fetchImpl = globalThis.fetch, timeoutMs = 30_000 }) {
    this.url = String(url || '').replace(/\/+$/, '');
    this.tokenFile = tokenFile;
    this.fetch = fetchImpl;
    this.timeoutMs = timeoutMs;
  }

  get enabled () { return !!this.url; }

  token () {
    try { return fs.readFileSync(this.tokenFile, 'utf8').trim(); } catch { return ''; }
  }

  /** The answer as it comes (a photo or video of the owner's Drive for a widget); a refusal as ConnectError. */
  async stream (p, body, { timeoutMs = this.timeoutMs } = {}) {
    let r;
    try {
      r = await this.fetch(`${this.url}${p}`, {
        method: 'POST', signal: AbortSignal.timeout(timeoutMs), body: JSON.stringify(body),
        headers: { authorization: `Bearer ${this.token()}`, 'content-type': 'application/json' },
      });
    } catch {
      throw new ConnectError(503, 'connector_unreachable', 'The server could not reach its connector; try again in a minute');
    }
    if (r.ok) return r;
    const json = await r.json().catch(() => null);
    throw new ConnectError(r.status < 500 && r.status !== 401 ? 400 : 502, 'connector_error', String(json?.error || 'The connector gave no usable answer').slice(0, 300));
  }

  /** The JSON answer; a refusal as ConnectError with the connector's own sentence and code. */
  async call (method, p, body = undefined, { timeoutMs = this.timeoutMs } = {}) {
    let r;
    try {
      r = await this.fetch(`${this.url}${p}`, {
        method, signal: AbortSignal.timeout(timeoutMs),
        headers: { authorization: `Bearer ${this.token()}`, ...(body !== undefined ? { 'content-type': 'application/json' } : {}) },
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
    } catch {
      throw new ConnectError(503, 'connector_unreachable', 'The server could not reach its connector; try again in a minute');
    }
    const json = await r.json().catch(() => null);
    if (r.status === 401) throw new ConnectError(503, 'connector_unreachable', 'The connector refused this server (its token is not set up)');
    // designed and not built yet on this server (a sign-in kind before its migration): said as it is, not as a fault
    if (r.status === 501 && json?.code === 'not_enabled') throw new ConnectError(501, 'not_enabled', String(json.error || 'Not built yet').slice(0, 300));
    if (r.status >= 500 || !json || typeof json !== 'object') {
      throw new ConnectError(502, 'connector_error', String(json?.error || 'The connector gave no usable answer').slice(0, 300));
    }
    if (r.status >= 400) {
      const { error, code, ...extra } = json;
      throw new ConnectError(r.status, String(code || 'bad_request'), String(error || 'refused').slice(0, 300), pickExtra(extra));
    }
    return json;
  }
}

function pickExtra (extra) {
  const out = {};
  if (Array.isArray(extra.needs)) out.needs = extra.needs.map(String).filter((k) => KEY.test(k));
  if (Array.isArray(extra.reasons)) out.reasons = extra.reasons.slice(0, 12).map((r) => String(r).slice(0, 300));
  if (Number.isInteger(extra.retryAfterSec) && extra.retryAfterSec > 0) out.retryAfterSec = Math.min(extra.retryAfterSec, 86_400);
  return out;
}

const num = (v) => (Number.isFinite(Number(v)) ? Number(v) : 0);

/** A QR code as the apps draw it: {size, rows} of "0"/"1" (1 dark), square; null when it is not one. */
export function shapeQr (qr) {
  if (!qr || !Array.isArray(qr.rows) || !qr.rows.length) return null;
  if (!qr.rows.every((r) => typeof r === 'string' && /^[01]+$/.test(r) && r.length === qr.rows.length)) return null;
  return { size: qr.rows.length, rows: qr.rows };
}

/** A sign-in as the apps see it: the documented fields only. */
export function shapeLogin (l) {
  if (!l || typeof l !== 'object' || !LOGIN_STATES.has(l.state)) return null;
  const out = { id: String(l.id), state: l.state, message: String(l.message || ''), at: num(l.at) };
  if (l.state === 'open_url' || (l.url && HTTPS.test(String(l.url)))) {
    if (typeof l.url === 'string' && HTTPS.test(l.url)) out.url = l.url;
  }
  const qr = l.state === 'qr' ? shapeQr(l.qr) : null;
  if (qr) {
    out.qr = qr;
    out.expires = num(l.expires);
  }
  if (l.state === 'qr' && typeof l.link === 'string' && TG_LOGIN.test(l.link)) out.link = l.link;
  if (l.state === 'password') out.hint = String(l.hint || '');
  if (typeof l.phone === 'string' && /^[0-9]{4}$/.test(l.phone)) out.phone = l.phone;
  return out;
}

/**
 * Each WhatsApp phone (docs/API.md "WhatsApp phones"): its number, the Google account it backs up to and whether that
 * account is signed in, whether it is a WhatsApp Business number, and its backup key's name. Documented fields only.
 */
export function shapePhones (list) {
  return (Array.isArray(list) ? list : []).filter((p) => p && /^[0-9]{7,15}$/.test(String(p.number))).map((p) => ({
    number: String(p.number), last4: String(p.number).slice(-4), first: p.first === true,
    email: String(p.email || ''), ownEmail: p.ownEmail === true, signedIn: p.signedIn === true, business: p.business === true,
    key: /^WHATSAPP_DECRYPTION_KEY(_[0-9]{7,15})?$/.test(String(p.key)) ? String(p.key) : '',
    keySet: p.keySet === true, ownKey: p.ownKey === true,
  }));
}

// The guided Google setup (Settings ▸ Connections ▸ Google, docs/API.md "Google setup"): the Google Cloud pages each
// step opens. Kept here, not in the apps, so a page Google moves is fixed with a server update. `project`: the client's
// project number, once the client is known (the console then opens that project instead of asking).
const CONSOLE = 'https://console.cloud.google.com';
const API_IDS = 'gmail.googleapis.com,calendar-json.googleapis.com,people.googleapis.com,drive.googleapis.com,sheets.googleapis.com';
export function googleLinks (project = '', clientType = 'web') {
  const p = /^[0-9]{4,20}$/.test(project) ? `project=${project}` : '';
  const q = (u, sep = '?') => (p ? `${u}${sep}${p}` : u);
  return {
    // Personal mode: one page makes the project, the app and the client; only the account that makes it can link
    personal: `${CONSOLE}/auth/overview/personal?clientType=${clientType === 'desktop' ? 'desktop' : 'web'}`,
    project: `${CONSOLE}/projectcreate`,
    apis: q(`${CONSOLE}/flows/enableapi?apiid=${API_IDS}`, '&'),
    consent: q(`${CONSOLE}/auth/overview`),
    publish: q(`${CONSOLE}/auth/audience`),
    client: q(`${CONSOLE}/auth/clients/create`),
    clients: q(`${CONSOLE}/auth/clients`),
    permissions: 'https://myaccount.google.com/permissions',
  };
}
// Two ways through: `personal` (one account; Google's Personal mode does project, app and client in one page, with no
// unverified-app screen and no 7-day limit) and `external` (any number of accounts: the app published as External).
// The client step makes the client and gives it to the server; the APIs come after it, so their page opens the
// client's own project.
export const GOOGLE_PATHS = {
  personal: ['personal', 'apis', 'link', 'check'],
  external: ['project', 'consent', 'publish', 'client', 'apis', 'link', 'check'],
};
const GOOGLE_PARTS = ['gmail', 'calendar', 'contacts'];
const TERMINAL_REDIRECT = 'http://localhost:8765/';

/**
 * This server's own address for Google's answer to "Link account", or '' when Google would not take it: Google wants
 * https and a name (no IP address, no localhost) for a web client's redirect address.
 */
export function googleCallback (publicOrigin, basePath = '') {
  let u;
  try { u = new URL(String(publicOrigin || '')); } catch { return ''; }
  const host = u.hostname.toLowerCase();
  if (u.protocol !== 'https:' || !host.includes('.') || /^[0-9.]+$/.test(host) || host.includes(':') ||
      host === 'localhost' || host.endsWith('.localhost') || host.endsWith('.example.com') || host === 'example.com') return '';
  const base = String(basePath || '').replace(/\/+$/, '');
  if (base && !/^(\/[A-Za-z0-9._~-]+)+$/.test(base)) return '';
  return `https://${host}${u.port ? `:${u.port}` : ''}${base}/api/v1/connect/google/callback`;
}

/** Where a connector's sign-in (OAuth) sends the browser back to: this server's own address, '' when no provider would take it. */
export function oauthCallback (publicOrigin, basePath = '') {
  return googleCallback(publicOrigin, basePath).replace(/\/google\/callback$/, '/oauth/callback');
}

const n0 = (v) => (Number.isFinite(Number(v)) ? Number(v) : 0);
const API_STATES = new Set(['ok', 'disabled', 'no_scope', 'failed', 'skipped']);
const REDIRECT_STATES = new Set(['ok', 'missing', 'unknown']);

function shapeCheck (c) {
  if (!c || typeof c !== 'object') return null;
  return {
    at: n0(c.at), ok: c.ok === true,
    accounts: (Array.isArray(c.accounts) ? c.accounts : []).map((a) => ({
      label: String(a?.label || ''), email: String(a?.email || ''),
      token: { ok: a?.token?.ok === true, message: String(a?.token?.message || '') },
      apis: Object.fromEntries(GOOGLE_PARTS.filter((p) => a?.apis?.[p]).map((p) => {
        const x = a.apis[p];
        return [p, {
          state: API_STATES.has(x.state) ? x.state : 'failed', count: n0(x.count), message: String(x.message || ''),
          ...(typeof x.fixUrl === 'string' && x.fixUrl.startsWith(`${CONSOLE}/`) ? { fixUrl: x.fixUrl } : {}),
        }];
      })),
    })),
  };
}

/** The wizard's whole state from the connector's (no call to Google here: the apps show it at once). */
export function googleSetup (st, callback) {
  const g = st.google || {};
  const c = g.client || {};
  const project = /^[0-9]{4,20}$/.test(String(c.project || '')) ? String(c.project) : '';
  const redirects = c.redirects && typeof c.redirects === 'object' ? c.redirects : {};
  const clientSet = c.set === true || (!!st.keys?.GOOGLE_OAUTH_CLIENT_ID?.set && !!st.keys?.GOOGLE_OAUTH_CLIENT_SECRET?.set);
  const type = c.type === 'web' || c.type === 'desktop' ? c.type : '';
  // Google's answer comes to this server when it has a public name and the client takes the address; else to the
  // device (a desktop client: any loopback port), as Settings ▸ Connections did before
  const via = callback && type !== 'desktop' ? 'server' : 'app';
  const redirectState = (u) => (REDIRECT_STATES.has(redirects[u]) ? redirects[u] : 'unknown');
  const redirectUris = via === 'server'
    ? [{ uri: callback, required: true, state: clientSet ? redirectState(callback) : 'unknown' },
        { uri: TERMINAL_REDIRECT, required: false, state: clientSet ? redirectState(TERMINAL_REDIRECT) : 'unknown' }]
    : [];
  const accounts = (g.accounts || []).map((a) => ({
    label: String(a.label), email: String(a.email || ''),
    parts: Array.isArray(a.parts) ? a.parts.filter((p) => GOOGLE_PARTS.includes(p)) : null,
    actions: a.actions === true, triage: a.triage === true, linkedAt: n0(a.linkedAt), expiresAt: n0(a.expiresAt),
    drive: a.drive === 'full' || a.drive === 'read' ? a.drive : null,
  }));
  const check = shapeCheck(g.check);
  const linkedAt = Math.max(0, ...accounts.map((a) => a.linkedAt));
  const disabled = !!check?.accounts.some((a) => Object.values(a.apis).some((x) => x.state === 'disabled'));
  const testing = accounts.some((a) => a.expiresAt > 0);
  const path = c.path === 'personal' || c.path === 'external' ? c.path : '';
  const clientDone = clientSet && (via === 'app' || redirectState(callback) !== 'missing');
  const done = {
    personal: clientDone,
    project: clientSet,
    // no way to see the APIs before an account is linked: the step counts as done once one is (the check then says)
    apis: clientSet && !disabled && accounts.length > 0,
    consent: clientSet,
    publish: clientSet && !testing,
    client: clientDone,
    link: accounts.length > 0,
    check: !!check?.ok && check.at >= linkedAt && accounts.length > 0,
  };
  const login = shapeLogin(st.logins?.google);
  const next = (ids) => ids.find((id) => !done[id]) || ids.at(-1);
  return {
    // the path the client was set up with ('' before, or when set elsewhere): the apps open that one
    path, paths: GOOGLE_PATHS, done, next: { personal: next(GOOGLE_PATHS.personal), external: next(GOOGLE_PATHS.external) },
    finished: done.client && done.link && done.check,
    via, clientType: via === 'server' ? 'web' : 'desktop', redirectUris,
    links: googleLinks(project, via === 'server' ? 'web' : 'desktop'),
    client: { set: clientSet, project, type, path, checkedAt: n0(c.checkedAt) },
    accounts, testing, check, login,
    labelPattern: '^[a-z][a-z0-9_]{0,15}$',
  };
}

/** Why each connection that cannot be switched on here is not offered (the connector's `unavailable`; an older
 *  connector sends none, and then every connection is offered). */
function unavailableOf (st) {
  const u = st.unavailable && typeof st.unavailable === 'object' && !Array.isArray(st.unavailable) ? st.unavailable : {};
  return Object.fromEntries(CONNECTIONS.filter((id) => typeof u[id] === 'string' && u[id]).map((id) => [id, u[id].slice(0, 300)]));
}

/** The six connections from the connector's state (docs/API.md "Connections"), less those this server cannot switch on
 *  (an image it has not got and cannot pull, such as meeting notes on a release that does not ship their server): the
 *  apps draw what this lists, so a switch that can only fail is never shown. One that is on, or switching, stays. */
export function connections (st) {
  const unavailable = unavailableOf(st);
  return allConnections(st).filter((c) => !unavailable[c.id] || c.module?.on || c.state === 'switching');
}

function allConnections (st) {
  const keys = st.keys || {};
  const modules = new Set((st.modules || []).map(String));
  const busy = st.busy && CONNECTIONS.includes(st.busy.id) ? st.busy : null;
  const logins = st.logins || {};
  // what the apps call each key (the connector's catalog), never its variable name
  const labels = Object.fromEntries((st.catalog || []).map((c) => [String(c.key), String(c.label || '')]));
  return CONNECTIONS.map((id) => {
    const needs = (NEEDS[id] || []).filter((k) => !keys[k]?.set);
    const module = MODULE[id] ? { name: MODULE[id], on: modules.has(MODULE[id]) && (id !== 'google' || modules.has('calendar')) } : null;
    const login = shapeLogin(logins[id]);
    let accounts = [];
    let connected = false;
    let detail = '';
    let signedOut = '';
    let signedOutAt = 0;
    if (id === 'google') {
      accounts = (st.google?.accounts || []).map((a) => ({ label: String(a.label), email: String(a.email || '') }));
      connected = accounts.length > 0 && module.on;
      detail = connected ? `Connected: ${accounts.map((a) => a.email || a.label).join(', ')}` : '';
    } else if (id === 'whatsapp') {
      connected = !!st.whatsapp?.signedIn && module.on;
      if (st.whatsapp?.email) accounts = [{ label: 'backup', email: String(st.whatsapp.email) }];
      detail = connected ? `Connected: ${st.whatsapp.email}` : '';
    } else if (id === 'telegram') {
      connected = !!st.telegram?.signedIn && module.on;
      if (st.telegram?.user) accounts = [{ label: 'account', email: String(st.telegram.user) }];
      detail = connected ? `Connected${st.telegram?.user ? `: ${st.telegram.user}` : ''}` : '';
      if (module.on && telegramSignedOut(st)) {
        signedOut = TELEGRAM_SIGNED_OUT;
        signedOutAt = num(st.telegram.signedOut.at);
      }
    } else if (id === 'bot') {
      connected = !!st.bot?.token && !!st.bot?.owner;
      if (st.bot?.username) accounts = [{ label: 'bot', email: `@${st.bot.username}` }];
      detail = connected ? `Connected${st.bot?.username ? `: @${st.bot.username}` : ''}` : '';
    } else if (id === 'meetings') {
      connected = module.on;
      detail = connected ? 'On: record in the app, the notes appear in Meetings' : '';
    } else if (id === 'tailnet') {
      connected = module.on && st.tailnet?.state === 'Running';
      detail = connected ? 'On: this server is in your tailnet' : '';
    }
    const switched = st.switched?.[id];
    let state;
    if (busy?.id === id) {
      state = 'switching';
      detail = String(busy.message || 'Switching…');
    } else if (connected) {
      state = 'connected';
    } else if (needs.length) {
      state = 'needs_keys';
      detail = NEEDS_TEXT[id];
    } else if (signedOut && !(login && (!FINAL.has(login.state) || (login.state === 'failed' && num(login.at) >= signedOutAt)))) {
      // Telegram dropped the server's session: failed, so the apps offer the sign-in again (docs/API.md); a sign-in
      // under way, or one that failed since, says its own state
      state = 'failed';
      detail = signedOut;
    } else if (login?.state === 'failed' || (switched && !switched.ok && num(switched.at) >= (login?.at || 0))) {
      state = 'failed';
      detail = login?.state === 'failed' && num(login.at) >= num(switched?.at) ? login.message : String(switched?.message || login?.message || '');
    } else if (module?.on) {
      state = 'ready';
      detail = id === 'tailnet' ? 'On; sign in to Tailscale to join your tailnet' : 'On; not signed in yet';
    } else {
      state = 'off';
      detail = id === 'bot' && st.bot?.token ? 'Token saved; send your bot a message to finish' : 'Off';
    }
    const label = (k) => labels[k] || 'key';
    let history = null;
    if (id === 'telegram' || id === 'whatsapp') {
      // the history import: off until he opts in (by signing in), then connecting, importing, done
      const imp = st.imports?.[id];
      const running = login && LOGIN_STATES.has(login.state) && !FINAL.has(login.state);
      if (signedOut) history = historyOf('failed', 'Stopped: Telegram signed Suslik out', signedOutAt);
      else if (imp && HISTORY_STATES.has(imp.state)) history = historyOf(imp.state, imp.message, imp.at, imp.outcome);
      else if (connected) history = historyOf('done', 'Backed up; new messages are backed up every day');
      else if (busy?.id === id || running) history = historyOf('connecting', 'Connecting');
      else history = historyOf('off', 'Not imported');
    }
    return {
      id, title: TITLE[id], blurb: SPEC[id].blurb, kind: SPEC[id].kind, history, needsKeys: needs.map((key) => ({ key, label: label(key) })), state, detail, needs, module, accounts, login,
      ...(id === 'whatsapp' ? { phones: shapePhones(st.whatsapp?.phones) } : {}),
    };
  });
}

// More connectors (docs/API.md "More connectors"): the connector's catalog beyond the six connections, passed on with
// the documented fields only. Values never come back from the connector; this checks the shapes anyway.
export const MORE_ID = /^[a-z][a-z0-9-]{0,23}$/;
const MORE_KINDS = new Set(['form', 'keys']);
export const PROPOSAL_ID = /^p[a-f0-9]{16}$/;
const MORE_STATES = new Set(['off', 'connected', 'waiting', 'failed', 'unavailable']);
// The Inbox item's one button: its tap goes to the assistant as "[action: Restart]" in the item's chat.
const RESTART_ACTION = Object.freeze({ id: 'restart', label: 'Restart' });
const CUSTOM_TIMEOUT_MS = 120_000;   // the connector checks a new server from both sides and restarts its proxy
export const text = (v, max = 500) => String(v ?? '').slice(0, max);

function shapeField (f) {
  if (!f || typeof f !== 'object' || !/^[a-z][a-zA-Z0-9_]{0,31}$/.test(String(f.name))) return null;
  return { name: String(f.name), label: text(f.label, 80), secret: f.secret === true, placeholder: text(f.placeholder, 80),
    pattern: text(f.pattern, 300), hint: text(f.hint, 160) };
}

const AUTH_KINDS = new Set(['token', 'oauth2', 'form', 'none']);
const SUMMARY_LINES = 12;
const lines = (v, max = 300) => (Array.isArray(v) ? v : []).slice(0, SUMMARY_LINES).map((x) => text(x, max));

/** `auth[]`: how a connector signs in: {kind, label, field?, steps?}; a token's one field, never a value. */
function shapeAuth (list) {
  return (Array.isArray(list) ? list : []).filter((a) => a && AUTH_KINDS.has(a.kind)).map((a) => {
    const out = { kind: a.kind, label: text(a.label, 80) };
    if (a.kind === 'token' && a.field && typeof a.field === 'object') out.field = shapeField({ ...a.field, name: 'token', secret: true });
    if (Array.isArray(a.steps)) out.steps = lines(a.steps);
    return out;
  });
}

/** The approval sheet's text, built by the connector service from the definition (never the author's own words). */
export function shapeSummary (s) {
  if (!s || typeof s !== 'object') return null;
  return {
    fetches: lines(s.fetches), domains: lines(s.domains, 253), every: text(s.every, 80), stores: lines(s.stores),
    needs: (Array.isArray(s.needs) ? s.needs : []).slice(0, SUMMARY_LINES).map((n) => ({ kind: text(n?.kind ?? 'token', 20), label: text(n?.label ?? n, 300) })),
    script: s.script && typeof s.script === 'object' ? { lines: num(s.script.lines) } : null,
  };
}

const list = (v, n) => (Array.isArray(v) ? v : []).filter((x) => x && typeof x === 'object').slice(0, n);

/** The module page of one of the owner's own modules (the module doctor): resources, history, fixes waiting for him. */
export function shapeCare (c) {
  return {
    usage: list(c.usage, 4).map((u) => ({
      container: text(u.container, 60), startedAt: text(u.startedAt, 40), pids: num(u.pids), pidsLimit: num(u.pidsLimit),
      pidsAtStart: num(u.pidsAtStart), memMb: num(u.memMb), memLimitMb: num(u.memLimitMb),
      memMbAtStart: num(u.memMbAtStart), cpuPct: num(u.cpuPct), at: num(u.at),
    })),
    history: list(c.history, 20).map((h) => ({ at: num(h.at), container: text(h.container, 60), event: text(h.event, 80), why: text(h.why, 300), by: text(h.by, 80) })),
    pending: list(c.pending, 10).filter((p) => /^[a-f0-9]{16,24}$/.test(String(p.id)))
      .map((p) => ({ id: String(p.id), sentence: text(p.sentence, 300), tier: text(p.tier, 10), expires: num(p.expires) })),
  };
}

function shapeRun (r) {
  if (!r || typeof r !== 'object') return null;
  const out = { at: num(r.at), ok: r.ok === true, message: text(r.message, 300) };
  if (typeof r.reason === 'string' && r.reason.trim()) out.reason = text(r.reason, 300);   // documented, never passed on before
  if (typeof r.job === 'string' && /^[a-z0-9][a-z0-9-]{0,63}$/.test(r.job)) out.job = r.job;
  return { ...out, ...runEndFields(r) };      // the real outcome: state, reason, result (scripts/action_outcome.py)
}

const DIGEST64 = /^[a-f0-9]{64}$/;
/** An add-on's schedule as parts the apps say in the reader's own time format (scripts/addons.py schedule_parts): its
 * kind, and whichever of its next scheduled moment (at), its weekdays (days, as the schema spells them) and its interval
 * (minutes) the connector sent. */
export function shapeScheduleParts (p) {
  if (!p || typeof p !== 'object' || !/^[a-z]{1,16}$/.test(String(p.kind))) return null;
  const out = { kind: String(p.kind) };
  if (p.minutes !== undefined) out.minutes = num(p.minutes);
  if (p.at !== undefined) out.at = p.at == null ? null : num(p.at);
  if (Array.isArray(p.days)) out.days = p.days.map(String).filter((d) => /^[a-z]{3}$/.test(d)).slice(0, 7);
  return out;
}

/** An add-on's row (scripts/addons.py view): what it reads, writes, when, what it reached, its last and next run. */
export function shapeAddon (a) {
  if (!a || typeof a !== 'object') return null;
  const run = a.lastRun && typeof a.lastRun === 'object'
    ? { at: num(a.lastRun.at), ok: a.lastRun.ok === true, did: text(a.lastRun.did, 500), why: text(a.lastRun.why, 300),
      ...(a.lastRun.error ? { error: text(a.lastRun.error, 400) } : {}),
      ...(DIGEST64.test(String(a.lastRun.digest)) ? { digest: String(a.lastRun.digest) } : {}) } : null;
  return {
    schedule: text(a.schedule, 80), scheduleParts: shapeScheduleParts(a.scheduleParts), reads: lines(a.reads), writes: lines(a.writes), reach: lines(a.reach), gets: lines(a.gets),
    recipe: typeof a.recipe === 'string' && /^[a-z][a-z-]{0,30}$/.test(a.recipe) ? a.recipe : null,
    lastRun: run, lastOk: a.lastOk == null ? null : num(a.lastOk), nextRun: a.nextRun == null ? null : num(a.nextRun),
    previous: a.previous && DIGEST64.test(String(a.previous.digest)) ? { digest: String(a.previous.digest) } : null,
    folder: a.folder ? text(a.folder, 120) : null, tests: a.tests == null ? null : num(a.tests),
    ...(typeof a.setup === 'string' && a.setup ? { setup: text(a.setup, 300) } : {}),
  };
}

const CODE_MAX = 32 * 1024;
const SAMPLE_MAX = 256 * 1024;

/** The approval sheet's add-on part (connectors_registry _addon_sheet): built from the description, plus the code. */
export function shapeAddonSheet (a) {
  if (!a || typeof a !== 'object') return null;
  const p = a.proof && typeof a.proof === 'object' ? a.proof : null;
  const t = p?.tests && typeof p.tests === 'object' ? p.tests : {};
  const d = p?.dryRun && typeof p.dryRun === 'object' ? p.dryRun : {};
  const samples = {};
  for (const [k, v] of Object.entries(a.samples && typeof a.samples === 'object' ? a.samples : {})) {
    if (ADDON_SAMPLE_RE.test(k) && typeof v === 'string') samples[k] = v.slice(0, SAMPLE_MAX);
  }
  return {
    when: text(a.when, 80), whenParts: shapeScheduleParts(a.whenParts), reads: lines(a.reads), writes: lines(a.writes), reach: lines(a.reach), gets: lines(a.gets),
    cant: text(a.cant, 300), params: lines(a.params), changes: lines(a.changes),
    recipe: typeof a.recipe === 'string' && /^[a-z][a-z-]{0,30}$/.test(a.recipe) ? a.recipe : null,
    proof: p ? {
      state: ['checking', 'passed', 'failed'].includes(p.state) ? p.state : 'checking',
      tests: { passed: num(t.passed), failed: num(t.failed), failure: text(t.failure, 400) },
      dryRun: { ok: d.ok === true, did: text(d.did, 200), files: lines(d.files, 300).slice(0, 5), count: num(d.count),
        messages: num(d.messages), why: text(d.why, 300), sample: text(d.sample, 1500), message: text(d.message, 400) },
    } : null,
    code: typeof a.code === 'string' ? a.code.slice(0, CODE_MAX) : null,
    tests: typeof a.tests === 'string' ? a.tests.slice(0, CODE_MAX) : null,
    previousCode: typeof a.previousCode === 'string' ? a.previousCode.slice(0, CODE_MAX) : null,
    samples,
  };
}

// spec §10: what the connector framework adds to an entry; each is left out when the connector service does not send it
function shapeFramework (c) {
  const out = {};
  if (c.source === 'catalog' || c.source === 'custom') out.source = c.source;
  if (Array.isArray(c.auth)) out.auth = shapeAuth(c.auth);
  if (typeof c.on === 'boolean') out.on = c.on;
  if (c.memory && typeof c.memory === 'object') out.memory = { on: c.memory.on === true, episodes: num(c.memory.episodes), ready: num(c.memory.ready) };
  if (c.lastRun !== undefined) out.lastRun = shapeRun(c.lastRun);
  // the run the server started itself (after approve, on, an update): queued, running, done with a count or failed with why
  if (c.started !== undefined) out.started = shapeOutcome(c.started);
  if (typeof c.needsSignin === 'boolean') out.needsSignin = c.needsSignin;
  if (c.restartable === true) out.restartable = true;
  if (c.care && typeof c.care === 'object') out.care = shapeCare(c.care);
  if (c.summary) out.summary = shapeSummary(c.summary);
  if (/^[a-f0-9]{64}$/.test(String(c.digest))) out.digest = String(c.digest);
  if (c.addon && typeof c.addon === 'object') out.addon = shapeAddon(c.addon);
  return out;
}

/** `more.proposals[]`: {id, title, state: new|update, at}. */
export function shapeProposals (list) {
  return (Array.isArray(list) ? list : []).filter((p) => PROPOSAL_ID.test(String(p?.id)))
    .map((p) => ({ id: String(p.id), title: text(p.title, 80), state: p.state === 'update' ? 'update' : 'new', at: num(p.at),
      ...(p.kind === 'addon' ? { kind: 'addon' } : {}) }));
}

export function shapeConnector (c) {
  if (!c || typeof c !== 'object' || !MORE_ID.test(String(c.id)) || !MORE_KINDS.has(c.kind)) return null;
  const link = c.link && typeof c.link === 'object' && HTTPS.test(String(c.link.url)) ? { title: text(c.link.title, 80), url: String(c.link.url).slice(0, 8192) } : null;
  return {
    id: String(c.id), title: text(c.title, 80), blurb: text(c.blurb, 200), reads: text(c.reads, 200), kind: c.kind,
    state: MORE_STATES.has(c.state) ? c.state : 'off', detail: text(c.detail, 300),
    accounts: (Array.isArray(c.accounts) ? c.accounts : []).map((a) => ({ label: text(a?.label, 40), name: text(a?.name, 120) })),
    multiple: c.multiple === true,
    fields: (Array.isArray(c.fields) ? c.fields : []).map(shapeField).filter(Boolean),
    steps: (Array.isArray(c.steps) ? c.steps : []).map((x) => text(x, 300)).slice(0, 8),
    link,
    needsKeys: (Array.isArray(c.needsKeys) ? c.needsKeys : []).filter((k) => KEY.test(String(k?.key))).map((k) => ({ key: String(k.key), label: text(k.label, 80) || 'key' })),
    ...shapeFramework(c),
  };
}

export function shapeCustom (c) {
  if (!c || typeof c !== 'object' || !MORE_ID.test(String(c.id))) return null;
  const host = text(c.host, 253);
  return { id: String(c.id), name: text(c.name, 40), url: HTTPS.test(String(c.url)) ? text(c.url, 300) : `https://${host}/`, host,
    header: /^[A-Za-z][A-Za-z0-9-]{0,63}$/.test(String(c.header)) ? String(c.header) : '',
    state: c.state === 'connected' ? 'connected' : 'failed', detail: text(c.detail, 300), tools: num(c.tools), at: num(c.at) };
}

/** `more` of GET /api/v1/connect; null from a connector that has none (an older one). */
export function shapeMore (m) {
  if (!m || typeof m !== 'object') return null;
  return {
    connectors: (Array.isArray(m.connectors) ? m.connectors : []).map(shapeConnector).filter(Boolean),
    custom: (Array.isArray(m.custom) ? m.custom : []).map(shapeCustom).filter(Boolean),
    customAvailable: m.customAvailable === true,
    customWhy: text(m.customWhy, 300),
    ...(Array.isArray(m.proposals) ? { proposals: shapeProposals(m.proposals) } : {}),
  };
}

export class Connect {
  constructor ({ client, notify = null, log = () => {}, callback = '' }) {
    this.client = client;
    this.callback = callback;       // googleCallback(): where Google sends "Link account"'s answer, '' = to the device
    this.notify = notify;
    this.log = log;
    this.told = new Map();          // what the owner was told already: `${id}:${kind}` -> at
  }

  get enabled () { return !!this.client?.enabled; }

  static check (id) {
    if (!CONNECTIONS.includes(id)) throw new ConnectError(404, 'unknown', 'No such connection');
  }

  async overview () {
    const st = await this.client.call('GET', '/v1/state');
    const list = connections(st);
    for (const c of list) {
      const s = st.switched?.[c.id];
      if (s?.ok && c.module) await this.tell(c.id, 'switch', num(s.at), `${c.title} switched ${c.module.on ? 'on' : 'off'}`);
      if (c.login?.state === 'done') await this.tell(c.id, 'login', c.login.at, `${c.title} connected`);
      if (c.history?.state === 'done' && c.history.at) {
        await this.tell(c.id, 'import', c.history.at, c.id === 'telegram' ? 'Your Telegram history is backed up' : 'Your WhatsApp history is backed up',
          'New messages are backed up every day. The Memory page shows how much of it is in your memory yet.');
      }
    }
    const busy = st.busy && CONNECTIONS.includes(st.busy.id) ? { id: st.busy.id, message: String(st.busy.message || ''), at: num(st.busy.at) } : null;
    const more = shapeMore(st.more);
    // the one extension standard's fields (extensions.js), only when the connector sends them (D54: until then the old ones)
    return { ...(more ? { connections: list, busy, more } : { connections: list, busy }), ...shapeOverview(st) };
  }

  /** Connect one of the catalog's further connectors with what its form asked (values pass through once). */
  async connectMore (id, body) {
    if (!MORE_ID.test(String(id))) throw new ConnectError(404, 'unknown', 'No such connector');
    const v = body?.values;
    if (!v || typeof v !== 'object' || Array.isArray(v)) throw new ConnectError(400, 'bad_request', 'values is an object');
    const values = {};
    for (const [k, x] of Object.entries(v)) {
      if (!/^[a-z][a-zA-Z0-9_]{0,31}$/.test(k) || typeof x !== 'string' || x.length > 4096) throw new ConnectError(400, 'bad_request', `${k} is text`);
      values[k] = x;
    }
    this.log(`connect: ${id} connecting`);
    const c = shapeConnector(await this.client.call('POST', `/v1/more/${id}`, { values }, { timeoutMs: CUSTOM_TIMEOUT_MS }));
    if (c?.state === 'connected') await this.tell(id, 'more', Math.floor(Date.now() / 1000), `${c.title} connected`);
    return c;
  }

  async disconnectMore (id, account) {
    if (!MORE_ID.test(String(id))) throw new ConnectError(404, 'unknown', 'No such connector');
    const q = account ? `?account=${encodeURIComponent(String(account).slice(0, 40))}` : '';
    this.log(`connect: ${id} disconnecting`);
    return shapeConnector(await this.client.call('DELETE', `/v1/more/${id}${q}`, undefined, { timeoutMs: CUSTOM_TIMEOUT_MS }));
  }

  /**
   * Restart one of the owner's own modules (or an extension's service) that stopped answering: the connector restarts
   * its containers and forgets their failures (scripts/liveness.py). Nothing is lost; it is back within a minute.
   */
  /** A WhatsApp phone's own Google account (`email`, "" = the first phone's) and Business switch (`business`). */
  async whatsappPhone (body) {
    const b = body && typeof body === 'object' && !Array.isArray(body) ? body : {};
    if (typeof b.number !== 'string' || !/^\+?[0-9]{7,15}$/.test(b.number)) throw new ConnectError(400, 'bad_request', 'number is the phone\'s digits');
    const out = { number: b.number.replace(/^\+/, '') };
    if (b.email !== undefined) {
      if (typeof b.email !== 'string' || b.email.length > 254) throw new ConnectError(400, 'bad_request', 'email is text');
      out.email = b.email;
    }
    if (b.business !== undefined) {
      if (typeof b.business !== 'boolean') throw new ConnectError(400, 'bad_request', 'business is true or false');
      out.business = b.business;
    }
    const r = await this.client.call('POST', '/v1/whatsapp/phones', out);
    this.log('connect: a whatsapp phone\'s settings changed');
    return { phones: shapePhones(r?.phones) };
  }

  async restart (id) {
    if (!MORE_ID.test(String(id))) throw new ConnectError(404, 'unknown', 'No such module');
    const r = await this.client.call('POST', `/v1/connectors/${id}/restart`, {}, { timeoutMs: CUSTOM_TIMEOUT_MS });
    this.log(`connect: ${id} restarted`);
    // only once its services answer again (the connector waits for that); else the call failed with a plain reason
    return { ok: true, restarted: (Array.isArray(r?.restarted) ? r.restarted : []).map((x) => text(x, 64)).slice(0, 8), ...outcomeFields(r) };
  }

  /** The owner's own MCP server: checked by the connector, then given to the assistant without its key. */
  async addCustom (body) {
    const b = body && typeof body === 'object' && !Array.isArray(body) ? body : {};
    const out = {};
    for (const k of ['name', 'url', 'header', 'value']) {
      if (b[k] === undefined || b[k] === null) continue;
      if (typeof b[k] !== 'string' || b[k].length > 4096) throw new ConnectError(400, 'bad_request', `${k} is text`);
      out[k] = b[k];
    }
    this.log('connect: adding a custom MCP server');
    const c = shapeCustom(await this.client.call('POST', '/v1/custom', out, { timeoutMs: CUSTOM_TIMEOUT_MS }));
    if (c) await this.tell(`custom-${c.id}`, 'more', c.at || Math.floor(Date.now() / 1000), `${c.name} added as a connector`, `The assistant can now use ${c.name} (${c.host}). Remove it in Settings ▸ Connections.`);
    return c;
  }

  /**
   * The copies of the backup (Settings ▸ Backups; scripts/copies_page.py): unsigned changes only. Turning one on, pausing
   * and removing it are the add-on's own (more/:id, connector.delete). A redirect address passes through once.
   */
  async copies (method, id, tail, body) {
    if (id !== null && !COPY_ID.test(String(id))) throw new ConnectError(404, 'unknown', 'No such copy');
    const b = body && typeof body === 'object' && !Array.isArray(body) ? body : {};
    let out;
    if (id === null) {
      throw new ConnectError(404, 'not_found', 'A copy is added as an add-on (POST /api/v1/connect/proposals)');
    } else if (tail === 'signin/input') {
      const v = b.values && typeof b.values === 'object' ? b.values : {};
      if (typeof v.redirect !== 'string' || v.redirect.length > 4096 || Object.keys(v).length !== 1) throw new ConnectError(400, 'bad_redirect', 'That isn\'t the address your browser showed after you allowed it.');
      out = await this.client.call('POST', `/v1/backup/copies/${id}/signin/input`, { values: { redirect: v.redirect } }, { timeoutMs: 30_000 });
    } else if (tail === 'signin') {
      out = await this.client.call(method, `/v1/backup/copies/${id}/signin`, method === 'POST' ? {} : undefined, { timeoutMs: 60_000 });
    } else if (tail === 'now') {
      const r = await this.client.call('POST', `/v1/backup/copies/${id}/now`, {});
      return { started: r?.started === true, since: Number.isInteger(r?.since) ? r.since : null };
    } else if (tail === '' && method === 'PUT') {
      if (!(Object.keys(b).length === 1 && (b.on === true || typeof b.folder === 'string'))) throw new ConnectError(400, 'bad_request', 'Send folder, or on: true to resume a paused copy.');
      out = await this.client.call('PUT', `/v1/backup/copies/${id}`, b);
    } else if (tail === '' && method === 'GET') {
      out = await this.client.call('GET', `/v1/backup/copies/${id}`);
    } else {
      throw new ConnectError(404, 'not_found', 'not found');
    }
    const c = shapeCopy(out);
    if (!c) throw new ConnectError(502, 'connector_error', 'The connector gave no usable answer');
    return c;
  }

  /** Back up now (Settings ▸ Backups): starts a backup-only run; the page shows its result when the run records it. */
  async backupNow () {
    const r = await this.client.call('POST', '/v1/backup/now', {});
    this.log('connect: a backup was started from the app');
    return { started: r?.started === true, since: Number.isInteger(r?.since) ? r.since : null };
  }

  async removeCustom (id) {
    if (!MORE_ID.test(String(id))) throw new ConnectError(404, 'unknown', 'No such server');
    this.log(`connect: removing custom MCP server ${id}`);
    await this.client.call('DELETE', `/v1/custom/${id}`, undefined, { timeoutMs: CUSTOM_TIMEOUT_MS });
    return { ok: true };
  }

  async one (id) {
    return (await this.overview()).connections.find((c) => c.id === id);
  }

  async module (id, on) {
    Connect.check(id);
    if (!MODULE[id]) throw new ConnectError(404, 'unknown', `${TITLE[id]} has no switch`);
    if (typeof on !== 'boolean') throw new ConnectError(400, 'bad_request', 'on is true or false');
    if (on) {
      const st = await this.client.call('GET', '/v1/state');
      const why = unavailableOf(st)[id];
      if (why) throw new ConnectError(409, 'unavailable', why);
      const needs = (NEEDS[id] || []).filter((k) => !st.keys?.[k]?.set);
      if (needs.length) throw new ConnectError(400, 'needs_keys', NEEDS_TEXT[id], { needs });
    }
    await this.client.call('PUT', `/v1/modules/${id}`, { on });
    this.log(`connect: ${id} module ${on ? 'on' : 'off'}`);
    return this.one(id);
  }

  async login (id) {
    Connect.check(id);
    const l = shapeLogin(await this.client.call('GET', `/v1/logins/${id}`));
    if (l?.state === 'done') await this.tell(id, 'login', l.at, `${TITLE[id]} connected`);
    return l;
  }

  async startLogin (id, body) {
    Connect.check(id);
    if (id === 'google') return this.startGoogle(body);
    const allowed = SPEC[id].start;
    if (!allowed) throw new ConnectError(404, 'unknown', `${TITLE[id]} has no sign-in`);
    const b = body && typeof body === 'object' && !Array.isArray(body) ? body : {};
    const out = {};
    for (const k of allowed) {
      if (b[k] === undefined) continue;
      if (typeof b[k] !== 'string' || b[k].length > 300) throw new ConnectError(400, 'bad_request', `${k} is text`);
      out[k] = b[k];
    }
    this.log(`connect: ${id} sign-in started`);
    return shapeLogin(await this.client.call('POST', `/v1/logins/${id}`, out));
  }

  /**
   * Google: `via: "server"` sends Google's answer to this server (googleCallback), else `redirectUri` is the device's
   * loopback address. `parts` (gmail, calendar, contacts; default all), `actions` (drafts and events), `triage`
   * (archive, mark read): what the account is linked for.
   */
  async startGoogle (body) {
    const b = body && typeof body === 'object' && !Array.isArray(body) ? body : {};
    if (typeof b.label !== 'string' || b.label.length > 40) throw new ConnectError(400, 'bad_request', 'label is text');
    const out = { label: b.label };
    if (b.via === 'server') {
      if (!this.callback) throw new ConnectError(400, 'no_callback', 'This server has no public address Google can send the answer to; link through this device');
      out.redirectUri = this.callback;
    } else {
      if (typeof b.redirectUri !== 'string' || b.redirectUri.length > 300) throw new ConnectError(400, 'bad_request', 'redirectUri is text');
      out.redirectUri = b.redirectUri;
      // Older Add account buttons always send the device address, even for
      // web clients. The connector can hand off through the registered web
      // callback. Keep desktop clients on the device.
      const loop = /^http:\/\/(?:127\.0\.0\.1|\[::1\]):([0-9]{2,5})\/$/.exec(b.redirectUri);
      if (this.callback && loop && Number(loop[1]) >= 1024 && Number(loop[1]) <= 65535) {
        const { google } = await this.client.call('GET', '/v1/state');
        const c = google?.client;
        if (c?.type === 'web' || (!c?.type && c?.redirects?.[TERMINAL_REDIRECT] === 'missing')) {
          out.redirectUri = this.callback;
        }
      }
    }
    if (b.parts !== undefined) {
      if (!Array.isArray(b.parts) || !b.parts.length || b.parts.some((p) => !GOOGLE_PARTS.includes(p))) {
        throw new ConnectError(400, 'bad_request', 'parts are gmail, calendar and contacts');
      }
      out.parts = [...new Set(b.parts)];
    }
    for (const k of ['actions', 'triage', 'drive']) {
      if (b[k] === undefined) continue;
      if (typeof b[k] !== 'boolean') throw new ConnectError(400, 'bad_request', `${k} is true or false`);
      out[k] = b[k];
    }
    this.log(`connect: google sign-in started (${out.redirectUri === this.callback ? 'server' : 'device'})`);
    return shapeLogin(await this.client.call('POST', '/v1/logins/google', out));
  }

  /** The guided setup's state: what is done, the next step, the pages to open, the last live check. */
  async googleSetup () {
    return googleSetup(await this.client.call('GET', '/v1/state'), this.callback);
  }

  /** Asks Google again which of the redirect addresses the client has (a few seconds). */
  async googleRedirects () {
    await this.client.call('POST', '/v1/google/redirects', { callback: this.callback });
    return this.googleSetup();
  }

  /** The live check: every account's token, each API it was linked for, a count each (a few seconds). */
  async googleCheck () {
    await this.client.call('POST', '/v1/google/check', {});
    return this.googleSetup();
  }

  /** Google's answer to "Link account", in the browser that approved it (no session: `state` is the proof). */
  async googleAnswer (q) {
    const query = q && typeof q === 'object' ? q : {};
    const state = typeof query.state === 'string' ? query.state : '';
    if (!/^[A-Za-z0-9_-]{16,64}$/.test(state)) return 'bad';
    if (typeof query.error === 'string') {
      // ends the sign-in only when the state is the running one's (a stranger's link cannot cancel it)
      const error = /^[a-z_]{1,40}$/.test(query.error) ? query.error : 'error';
      try {
        await this.client.call('POST', '/v1/logins/google/input', { state, error });
      } catch (e) {
        if (!(e instanceof ConnectError)) throw e;
        return e.code === 'wrong_state' ? 'old' : 'error';
      }
      return error === 'access_denied' ? 'denied' : 'error';
    }
    if (typeof query.code !== 'string' || !query.code || query.code.length > 1024) return 'bad';
    try {
      await this.client.call('POST', '/v1/logins/google/input', { state, code: query.code });
      return 'ok';
    } catch (e) {
      if (!(e instanceof ConnectError)) throw e;
      return e.code === 'wrong_state' ? 'old' : 'error';
    }
  }

  async cancel (id) {
    Connect.check(id);
    return shapeLogin(await this.client.call('DELETE', `/v1/logins/${id}`));
  }

  /** What a sign-in waits for: Google's code, the WhatsApp token, the Telegram password. Passed once, never logged. */
  async give (id, body, what) {
    const fields = SPEC[id]?.input?.find((f) => f.includes(what));
    if (!fields) throw new ConnectError(404, 'unknown', 'No such sign-in');
    const b = body && typeof body === 'object' ? body : {};
    const out = {};
    for (const k of fields) {
      if (typeof b[k] !== 'string' || !b[k] || b[k].length > 4096) throw new ConnectError(400, 'bad_request', `${k} is missing`);
      out[k] = b[k];
    }
    return shapeLogin(await this.client.call('POST', `/v1/logins/${id}/input`, out));
  }

  /**
   * A module the server's liveness job gave up on (scripts/liveness.py: it stopped answering and three restarts in
   * an hour did not help) becomes one Inbox item, with Restart: the tap goes to the assistant in that item's chat,
   * which asks for `restart <service>` (self-administration, with the owner's approval). Once per time it broke;
   * an older connector (404) or none: nothing. Called every two minutes (main.js).
   */
  async checkLiveness () {
    if (!this.notify || !this.client?.enabled) return;
    let r;
    try {
      r = await this.client.call('GET', '/v1/liveness');
    } catch {
      return;
    }
    for (const b of Array.isArray(r?.broken) ? r.broken : []) {
      const service = text(b?.service, 64);
      const at = num(b?.at);
      if (!/^[a-z][a-z0-9-]{0,63}$/.test(service) || !at) continue;
      const k = `liveness:${service}`;
      if (this.told.has(k) && this.told.get(k) >= at) continue;
      this.told.set(k, at);
      if (Date.now() / 1000 - at > 24 * 3600) continue;      // seen first long after: not news any more
      const title = text(b?.title, 80) || service;
      const why = text(b?.why, 300);
      try {
        await this.notify(1, {
          title: `${title} stopped answering`,
          body: `${title} stopped answering${why ? ` (${why})` : ''}, and restarting it by itself three times in an hour did not help. `
            + `Tap **Restart** and the assistant asks to restart it, or open Settings ▸ Connections ▸ ${title}.`,
          kind: 'health', priority: 'high', actions: [RESTART_ACTION], dedupeKey: `liveness:${service}:${at}`,
        });
        this.log(`connect: told the owner ${service} stopped answering`);
      } catch (e) {
        this.log(`connect: notification failed: ${e.message}`);
      }
    }
  }

  /**
   * Telegram signed the server out (the backup saw it; scripts/connector.py state() `telegram.signedOut`): one high
   * Inbox item that opens Settings ▸ Connections, where Telegram shows as failed with its sign-in, once per time it
   * happened, so it is never days of backups that took nothing (2026-12-01). Called every ten minutes (main.js).
   */
  async checkSignins () {
    if (!this.notify || !this.client?.enabled) return;
    let st;
    try {
      st = await this.client.call('GET', '/v1/state');
    } catch {
      return;
    }
    if (!telegramSignedOut(st) || !(st.modules || []).map(String).includes('telegram')) return;
    const at = num(st.telegram.signedOut.at);
    const k = 'telegram:signedout';
    if (!at || (this.told.has(k) && this.told.get(k) >= at)) return;
    this.told.set(k, at);
    if (Date.now() / 1000 - at > 7 * 24 * 3600) return;     // seen first long after: the Connections page says it
    // Telegram's own word for it (AUTH_KEY_UNREGISTERED) goes to the log, not to him
    if (/^[A-Za-z_]{1,40}$/.test(String(st.telegram.signedOut.reason || ''))) this.log(`connect: Telegram signed out: ${st.telegram.signedOut.reason}`);
    try {
      await this.notify(1, {
        title: 'Telegram signed Suslik out: sign in again',
        body: `Telegram ended the session Suslik uses to back up your chats, so the daily Telegram backup has stopped. `
          + 'Tap to open Settings ▸ Connections and sign in to **Telegram account** again. Nothing is lost: the next backup '
          + 'takes what came since.',
        kind: 'health', priority: 'high', target: 'suslik://settings/connections', dedupeKey: `connect:${k}:${at}`,
      });
      this.log('connect: told the owner Telegram signed the server out');
    } catch (e) {
      this.log(`connect: notification failed: ${e.message}`);
    }
  }

  async tell (id, kind, at, title, text = '') {
    if (!this.notify || !at) return;
    const k = `${id}:${kind}`;
    if (this.told.has(k) && this.told.get(k) >= at) return;
    const first = !this.told.has(k);
    this.told.set(k, at);
    // the first sight after a restart is not news unless it is recent
    if (first && Date.now() / 1000 - at > 600) return;
    try {
      await this.notify(1, { title, body: text || `${title} from the Suslik app (Settings ▸ Connections).`, kind: kind === 'import' ? 'setup' : 'security', priority: 'normal', dedupeKey: `connect:${k}:${at}` });
    } catch (e) {
      this.log(`connect: notification failed: ${e.message}`);
    }
  }
}

/**
 * What the host checks of a signed connector change, and the instruction it answers: {op, id, digestHead | data}. The
 * digest travels by its first 12 characters (the web panel's redactor hides longer hex), and the token not at all.
 */
export function connectorInstruction (op, a) {
  if (KEY_OPS.has(op)) {
    if (Object.keys(a).length) throw new ConnectError(400, 'bad_request', 'The backup key\'s changes have no arguments');
    return { op };
  }
  if (op === DEST_OP) return destInstruction(a);
  if (COPY_OPS.has(op)) return copyInstruction(op, a);
  const id = String(a.id ?? '');
  const digest = String(a.digest ?? '');
  if (op === 'connector.approve') {
    if (!PROPOSAL_ID.test(id) || !DIGEST.test(digest)) throw new ConnectError(400, 'bad_request', 'No such proposal');
    if (Object.hasOwn(a, 'secret') || (a.secretHash !== undefined && !DIGEST.test(String(a.secretHash)))) throw new ConnectError(400, 'bad_request', 'The token goes beside the signed request, as its hash');
    return { op, id, digestHead: digest.slice(0, 12) };
  }
  if (!MORE_ID.test(id)) throw new ConnectError(404, 'unknown', 'No such connector');
  if (op === 'connector.on') {
    if (!DIGEST.test(digest)) throw new ConnectError(400, 'bad_request', 'digest is the installed definition\'s');
    return { op, id, digestHead: digest.slice(0, 12) };
  }
  if (op === 'addon.rollback') {
    if (!DIGEST.test(digest)) throw new ConnectError(400, 'bad_request', 'digest is the earlier version\'s');
    return { op, id, digestHead: digest.slice(0, 12) };
  }
  if (a.data !== 'keep' && a.data !== 'forget') throw new ConnectError(400, 'bad_request', 'data is keep or forget');
  return { op, id, data: a.data };
}

/** backup.copy.*'s instruction: {op, id, head} for on, {op, id} for pause and delete (selfadmin/connectapi.py the same). */
export function copyInstruction (op, a) {
  if (typeof a.id !== 'string' || !COPY_ID.test(a.id)) throw new ConnectError(404, 'unknown', 'No such copy');
  const keys = Object.keys(a).sort().join(',');
  if (op === 'backup.copy.pause') {
    if (keys !== 'id') throw new ConnectError(400, 'bad_request', 'Pausing a copy names the copy only');
    return { op, id: a.id };
  }
  if (keys !== 'head,id' || typeof a.head !== 'string' || !COPY_HEAD.test(a.head)) throw new ConnectError(400, 'bad_request', 'Turning a copy on names the copy and what you saw of it');
  return { op, id: a.id, head: a.head };
}

/**
 * backup.destination's instruction: {op, destHead}, the first 12 hex of sha256 over the signed endpoint, bucket, access
 * key id and secret key hash (the host's redactor would hide an access key id, so the instruction never names one).
 */
export function destInstruction (a) {
  const keys = Object.keys(a).sort().join(',');
  if (keys !== 'accessKey,bucket,endpoint,secretHash') throw new ConnectError(400, 'bad_request', 'The change names the endpoint, the bucket, the access key and the secret key\'s hash, and the secret key goes beside it');
  const [endpoint, bucket, accessKey] = [a.endpoint, a.bucket, a.accessKey].map((v) => (typeof v === 'string' ? v : null));
  if (endpoint === null || !DEST_HOST.test(endpoint)) throw new ConnectError(400, 'bad_endpoint', 'The address is a host name such as fsn1.your-objectstorage.com.');
  if (bucket === null || !DEST_BUCKET.test(bucket) || bucket.includes('..')) throw new ConnectError(400, 'bad_bucket', 'A bucket name has 3 to 63 lower-case letters, digits, dots and dashes.');
  if (accessKey === null || !DEST_ACCESS.test(accessKey) || !DIGEST.test(String(a.secretHash))) throw new ConnectError(400, 'bad_keys', 'The access key and the secret key have only letters, digits and _ . : / + = -');
  return { op: DEST_OP, destHead: destHead(endpoint, bucket, accessKey, String(a.secretHash)) };
}

/**
 * The three signed connector changes (docs/API.md "Changing: signed requests") done by calling the connector service; a
 * sentence for the owner. The caller has verified the owner's signature: LocalPanel (no web panel here), or Secrets
 * when the web panel has verified it and said ok (secrets.js applyConnector).
 */
export async function connectorOp (client, op, a) {
  if (op === 'backup.key.export') {
    // the signed change's id, which the connector uses up before it reads the key: one look per signature
    if (typeof a.request !== 'string' || !EXPORT_REQUEST.test(a.request)) throw new ConnectError(400, 'bad_request', 'No signed request');
    const r = await client.call('POST', '/v1/backup/key/export', { request: a.request });
    if (typeof r.key !== 'string' || !BACKUP_KEY.test(r.key)) throw new ConnectError(502, 'connector_error', 'The connector gave no usable answer');
    return { message: 'This is your backup key. Keep it somewhere safe, off this server.', key: r.key };
  }
  if (op === 'backup.key.confirm') {
    await client.call('POST', '/v1/backup/key/confirm', { typed: String(a.secret ?? '') });
    return 'Backup key confirmed.';
  }
  if (op === DEST_OP) {
    destInstruction({ endpoint: a.endpoint, bucket: a.bucket, accessKey: a.accessKey, secretHash: a.secretHash });
    const { endpoint, bucket, accessKey } = a;
    if (crypto.createHash('sha256').update(String(a.secret), 'utf8').digest('hex') !== a.secretHash) throw new ConnectError(400, 'bad_secret', 'The secret key is not the one you confirmed; nothing was changed');
    if (typeof a.secret !== 'string' || !DEST_SECRET.test(a.secret)) throw new ConnectError(400, 'bad_keys', 'The access key and the secret key have only letters, digits and _ . : / + = -');
    const r = await client.call('POST', '/v1/backup/destination', { endpoint, bucket, accessKey, secretKey: a.secret }, { timeoutMs: DEST_TIMEOUT_MS });
    return text(r.message, 300) || 'Saved.';
  }
  if (COPY_OPS.has(op)) {
    if (op === 'backup.copy.pause') {
      const { id } = copyInstruction(op, { id: a.id });
      const r = await client.call('POST', `/v1/backup/copies/${id}/signed/pause`, {});
      return text(r.message, 300) || 'Paused.';
    }
    const { id, head } = copyInstruction(op, { id: a.id, head: a.head });
    const r = await client.call('POST', `/v1/backup/copies/${id}/signed/on`, { head });
    return text(r.message, 300) || 'Done.';
  }
  const id = String(a.id ?? '');
  const digest = String(a.digest ?? '');
  if (op === 'connector.approve') {
    if (!PROPOSAL_ID.test(id) || !DIGEST.test(digest)) throw new ConnectError(400, 'bad_request', 'No such proposal');
    if (a.secret !== undefined && a.secret !== null && (typeof a.secret !== 'string' || a.secret.length > 4096)) throw new ConnectError(400, 'bad_request', 'The token is text');
    const body = { digest, ...(typeof a.secret === 'string' && a.secret ? { secret: a.secret } : {}) };
    const r = await client.call('POST', `/v1/connectors/${id}/approve`, body, { timeoutMs: CUSTOM_TIMEOUT_MS });
    return `${text(r.id, 40) || 'The connector'} is approved and its first run starts now; its page shows how the run went. What it fetches stays out of memory until you turn memory on for it.`;
  }
  if (!MORE_ID.test(id)) throw new ConnectError(404, 'unknown', 'No such connector');
  if (op === 'connector.on') {
    if (!DIGEST.test(digest)) throw new ConnectError(400, 'bad_request', 'digest is the installed definition\'s');
    await client.call('PUT', `/v1/connectors/${id}`, { on: true, digest }, { timeoutMs: CUSTOM_TIMEOUT_MS });
    return `${id} is on.`;
  }
  if (op === 'addon.rollback') {
    if (!DIGEST.test(digest)) throw new ConnectError(400, 'bad_request', 'digest is the earlier version\'s');
    await client.call('POST', `/v1/connectors/${id}/rollback`, { digest }, { timeoutMs: CUSTOM_TIMEOUT_MS });
    return `${id} is back to its earlier version. The notes it wrote stay.`;
  }
  if (a.data !== 'keep' && a.data !== 'forget') throw new ConnectError(400, 'bad_request', 'data is keep or forget');
  await client.call('DELETE', `/v1/connectors/${id}?data=${a.data}`, undefined, { timeoutMs: CUSTOM_TIMEOUT_MS });
  return a.data === 'forget' ? `${id} was deleted with what it remembered.` : `${id} was deleted; what it remembered stays.`;
}

/**
 * Settings ▸ Secrets without the web panel: the internal JSON API secrets.js's PanelClient talks to
 * (secrets-panel/app.py InternalHandler), answered here with the connector as the store. secrets.js has checked the
 * owner, the device's signature and the rate limits before a change reaches `call`; here a device set-up is proven
 * with the owner's authenticator code (single use, as at sign-in), and keys go to the connector. Only API keys are
 * published (`only: ["keys"]`): no payments, Slack or self-administration without the panel.
 */
export class LocalPanel {
  constructor ({ client, auth, dataDir, now = () => Date.now(), log = () => {}, callback = '' }) {
    this.client = client;
    this.callback = callback;
    this.auth = auth;
    this.devicesFile = path.join(dataDir, 'connect-devices.json');
    this.resultsFile = path.join(dataDir, 'connect-requests.json');
    this.now = now;
    this.log = log;
    this.wrongCodes = 0;
    this.blockedUntil = 0;
  }

  get enabled () { return this.client.enabled; }

  readJson (file, fallback) {
    try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return fallback; }
  }

  writeJson (file, value) {
    const tmp = `${file}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(value), { mode: 0o600 });
    fs.renameSync(tmp, file);
  }

  devices () { return this.readJson(this.devicesFile, []).filter((d) => d && typeof d.key === 'string'); }

  /** PanelClient.call's interface: { status, json }. */
  async call (p, { method = 'GET', body = null } = {}) {
    try {
      if (method === 'GET' && p === '/internal/v1/secrets') return { status: 200, json: await this.overview() };
      if (method === 'GET' && p === '/internal/v1/devices') return { status: 200, json: { devices: this.devices() } };
      if (method === 'GET' && (p === '/internal/v1/payments' || p === '/internal/v1/selfadmin')) return { status: 200, json: { published: false } };
      if (method === 'POST' && p === '/internal/v1/requests') return await this.request(body || {});
      const m = /^\/internal\/v1\/requests\/([a-f0-9]{16,32})$/.exec(p);
      if (method === 'GET' && m) return { status: 200, json: await this.result(m[1]) };
      return { status: 404, json: { error: 'not found' } };
    } catch (e) {
      if (e instanceof ConnectError) return { status: e.status >= 500 ? 502 : e.status, json: { error: e.message } };
      throw e;
    }
  }

  async overview () {
    const st = await this.client.call('GET', '/v1/state');
    const results = this.readJson(this.resultsFile, []);
    const changed = {};
    for (const r of results) for (const k of r.keys || []) if (!changed[k] || changed[k].at < r.at) changed[k] = { at: r.at, by: `app:${r.by}` };
    const last = results.filter((r) => r.apply).at(-1);
    const keys = st.keys || {};
    const accounts = st.google?.accounts || [];
    const clientSet = !!keys.GOOGLE_OAUTH_CLIENT_ID?.set && !!keys.GOOGLE_OAUTH_CLIENT_SECRET?.set;
    return {
      generated: Math.floor(this.now() / 1000), panelUrl: null, only: ['keys'],
      secrets: (st.catalog || []).map((c) => ({
        key: c.key, label: c.label || '', description: c.description, required: c.required === true, set: !!keys[c.key]?.set, last4: keys[c.key]?.last4 || null,
        kind: 'secret', restartsAssistant: true, format: { hint: c.hint || '', pattern: c.pattern || '' }, changed: changed[c.key] || null,
      })),
      google: {
        configured: clientSet, scopes: ['gmail', 'calendar', 'contacts'], connectUrl: null, labelHint: '',
        needs: clientSet ? [] : ['GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET'], lastResult: null,
        accounts: accounts.map((a) => ({ label: a.label, email: a.email, linked: true, linkedAt: 0, tokenKey: `GOOGLE_REFRESH_TOKEN_${String(a.label).toUpperCase()}`, reloginUrl: null })),
      },
      slack: { createAppUrl: null, steps: [], notNeeded: '', workspaces: [] },
      apply: last ? { state: last.apply.state, at: last.apply.at, keys: last.keys, message: last.apply.message, source: 'app' } : null,
    };
  }

  remember (r) {
    const list = this.readJson(this.resultsFile, []).filter((x) => x.id !== r.id);
    list.push(r);
    this.writeJson(this.resultsFile, list.slice(-50));
  }

  async request (b) {
    let p;
    try { p = JSON.parse(String(b.payload)); } catch { return { status: 400, json: { error: 'bad request' } }; }
    if (this.readJson(this.resultsFile, []).some((r) => r.id === p.id)) return { status: 409, json: { error: 'sent already' } };
    const by = String(b.device_name || 'device').slice(0, 40);
    const done = (ok, message, extra = {}) => {
      this.remember({ id: p.id, ok, message, at: Math.floor(this.now() / 1000), by, ...extra });
      return { status: 202, json: { id: p.id, state: 'waiting' } };
    };
    const a = p.args || {};
    if (p.op === 'device.enroll') {
      if (this.now() < this.blockedUntil) return done(false, 'Too many wrong codes; try again in an hour');
      if (!this.auth?.checkOwnerCode(a.code)) {
        this.wrongCodes += 1;
        if (this.wrongCodes >= 5) { this.blockedUntil = this.now() + 3_600_000; this.wrongCodes = 0; }
        this.log('connect: a device set-up was refused (wrong code)');
        return done(false, 'Not set up: that code is not the one your authenticator shows now');
      }
      this.wrongCodes = 0;
      const name = String(a.name || 'device').replace(/[^\p{L}\p{N} .()'_-]/gu, '').slice(0, 40) || 'device';
      const list = this.devices().filter((d) => d.key !== b.key);
      list.push({ id: keyId(b.key), key: String(b.key), name, enrolled: Math.floor(this.now() / 1000) });
      this.writeJson(this.devicesFile, list);
      this.log(`connect: device key ${keyId(b.key)} set up`);
      return done(true, 'This device is set up.');
    }
    if (p.op === 'device.forget') {
      const list = this.devices();
      const left = list.filter((d) => d.id !== String(a.device));
      if (left.length === list.length) return done(false, 'No such device key');
      this.writeJson(this.devicesFile, left);
      return done(true, 'The device key was removed.');
    }
    if (CONNECTOR_OPS.has(p.op)) {
      // approve, turn on, delete: checked here and answered as an instruction; secrets.js carries it out on the connector
      // (with the token it kept: this file never sees it)
      try {
        return done(true, 'Confirmed. The server applies it now.', { connector: connectorInstruction(p.op, a) });
      } catch (e) {
        if (!(e instanceof ConnectError)) throw e;
        return done(false, e.message, { code: e.code });
      }
    }
    let changes = null;
    if (p.op === 'secret.set' || p.op === 'secret.clear') {
      if (!KEY.test(String(a.key))) return done(false, 'No such secret');
      changes = { [a.key]: p.op === 'secret.set' ? a.value : null };
    } else if (p.op === 'google.client') {
      // the OAuth client, both halves at once: the connector asks Google whether they belong together before saving
      try {
        const r = await this.client.call('POST', '/v1/google/client', {
          id: p.id, clientId: String(a.clientId ?? ''), clientSecret: String(a.clientSecret ?? ''),
          type: a.type === 'web' || a.type === 'desktop' ? a.type : '', path: a.path === 'personal' || a.path === 'external' ? a.path : '',
          callback: this.callback, by: `app:${by}`,
        });
        return done(true, String(r.message || 'Saved.'), { keys: ['GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET'], apply: r.apply });
      } catch (e) {
        if (!(e instanceof ConnectError)) throw e;
        return done(false, e.message);
      }
    } else if (p.op === 'google.unlink') {
      if (!/^[a-z][a-z0-9_]{0,15}$/.test(String(a.label))) return done(false, 'No such account');
      changes = { [`GOOGLE_REFRESH_TOKEN_${a.label.toUpperCase()}`]: null };
    } else {
      return done(false, 'Not on this server: payments, Slack and the assistant\'s requests need the web panel');
    }
    try {
      const r = await this.client.call('PUT', '/v1/keys', { id: p.id, changes, by: `app:${by}` });
      return done(true, String(r.message || 'Saved.'), { keys: Object.keys(changes), apply: r.apply });
    } catch (e) {
      if (!(e instanceof ConnectError)) throw e;
      return done(false, e.message);
    }
  }

  async result (id) {
    const r = this.readJson(this.resultsFile, []).find((x) => x.id === id);
    if (!r) return { id, state: 'waiting' };
    const out = { id, state: 'done', ok: r.ok, message: r.message, at: r.at };
    if (typeof r.code === 'string') out.code = r.code;
    if (r.connector && typeof r.connector === 'object') out.connector = r.connector;
    if (r.apply) {
      let apply = r.apply;
      if (apply.state === 'applying' || apply.state === 'staged') {
        apply = await this.client.call('GET', `/v1/keys/${id}`).catch(() => apply);
        if (apply.state !== r.apply.state) this.remember({ ...r, apply });
      }
      out.apply = { state: String(apply.state), keys: r.keys || [], at: num(apply.at), message: String(apply.message || '') };
    }
    return out;
  }
}

/** /api/v1/connect… for the owner's signed-in devices. */
export function registerConnect (api, connect) {
  const run = (fn) => async (req, reply) => {
    reply.header('cache-control', 'no-store');
    try {
      if (!connect?.enabled) throw new ConnectError(501, 'not_enabled', 'Connections are not set up on this server');
      if (req.device.user_id !== 1) throw new ConnectError(403, 'owner_only', 'Only the owner can connect accounts');
      const out = await fn(req, reply);
      if (out === null) throw new ConnectError(404, 'no_login', 'No sign-in ran');
      return out;
    } catch (e) {
      if (!(e instanceof ConnectError)) throw e;
      if (e.extra?.retryAfterSec) reply.header('retry-after', e.extra.retryAfterSec);
      return reply.code(e.status).send({ error: e.message, code: e.code, ...e.extra });
    }
  };
  api.get('/api/v1/connect', run(async () => {
    const out = await connect.overview();
    const ai = await aiAccount(connect.callback);
    if (ai) {
      out.more ??= shapeMore({});
      out.more.connectors.unshift(shapeConnector(ai));
      out.extensions?.unshift(shapeExtension(ai));
    }
    return out;
  }));
  api.put('/api/v1/connect/:id/module', run((req) => connect.module(req.params.id, req.body?.on)));
  api.post('/api/v1/connect/:id/login', { bodyLimit: 16 * 1024 }, run((req) => connect.startLogin(req.params.id, req.body)));
  api.get('/api/v1/connect/:id/login', run((req) => connect.login(req.params.id)));
  api.delete('/api/v1/connect/:id/login', run((req) => connect.cancel(req.params.id)));
  api.get('/api/v1/connect/google/setup', run(() => connect.googleSetup()));
  api.post('/api/v1/connect/google/redirects', run(() => connect.googleRedirects()));
  api.post('/api/v1/connect/google/check', run(() => connect.googleCheck()));
  api.post('/api/v1/connect/google/code', { bodyLimit: 16 * 1024 }, run((req) => connect.give('google', req.body, 'code')));
  api.post('/api/v1/connect/whatsapp/phone', { bodyLimit: 16 * 1024 }, run((req) => connect.whatsappPhone(req.body)));
  api.post('/api/v1/connect/whatsapp/token', { bodyLimit: 16 * 1024 }, run((req) => connect.give('whatsapp', req.body, 'token')));
  api.post('/api/v1/connect/telegram/password', { bodyLimit: 16 * 1024 }, run((req) => connect.give('telegram', req.body, 'password')));
  // More connectors (docs/API.md "More connectors")
  api.post('/api/v1/connect/more/:id', { bodyLimit: 16 * 1024 }, run((req) => connect.connectMore(req.params.id, req.body)));
  api.delete('/api/v1/connect/more/:id', run((req) => connect.disconnectMore(req.params.id, req.query?.account)));
  api.post('/api/v1/connect/:id/restart', run((req) => connect.restart(req.params.id)));
  api.post('/api/v1/connect/backup/now', run(async (req, reply) => { reply.code(202); return connect.backupNow(); }));
  // a copy's setup (the backup-copy add-on): its sign-in, Copy now, Resume; turning it on is signed (secrets.js)
  api.get('/api/v1/connect/backup/copies/:id', run((req) => connect.copies('GET', req.params.id, '', null)));
  api.put('/api/v1/connect/backup/copies/:id', { bodyLimit: 4 * 1024 }, run((req) => connect.copies('PUT', req.params.id, '', req.body)));
  api.post('/api/v1/connect/backup/copies/:id/signin', run((req) => connect.copies('POST', req.params.id, 'signin', null)));
  api.delete('/api/v1/connect/backup/copies/:id/signin', run((req) => connect.copies('DELETE', req.params.id, 'signin', null)));
  api.post('/api/v1/connect/backup/copies/:id/signin/input', { bodyLimit: 8 * 1024 }, run((req) => connect.copies('POST', req.params.id, 'signin/input', req.body)));
  api.post('/api/v1/connect/backup/copies/:id/now', run(async (req, reply) => { reply.code(202); return connect.copies('POST', req.params.id, 'now', null); }));
  api.post('/api/v1/connect/custom', { bodyLimit: 16 * 1024 }, run((req) => connect.addCustom(req.body)));
  api.delete('/api/v1/connect/custom/:id', run((req) => connect.removeCustom(req.params.id)));
}

// The browser's page after "Link account", per outcome of googleAnswer().
const GOOGLE_ANSWER_PAGES = {
  ok: ['Google said yes', 'Suslik is linking your account now. Go back to the app to see it finish.'],
  denied: ['Nothing was linked', 'Google was not allowed to share this account. Go back to Suslik and link it again if you meant to.'],
  old: ['This answer was used already', 'Each "Link account" works once and for 10 minutes. Go back to Suslik and start it again.'],
  bad: ['This link is incomplete', 'Google\'s answer is missing from this address. Go back to Suslik and start "Link account" again.'],
  error: ['Google sent an error', 'Nothing was linked. Go back to Suslik: it shows what to fix, then link again.'],
};

// The setup page's one-time Google link (setup-links.js), per outcome: the page it lands on when it cannot go on to Google.
const GOOGLE_SETUP_PAGES = {
  used: ['This link has been used', 'Each setup link starts one Google sign-in and works for an hour. Open the Suslik app and connect Google there: Settings ▸ Connections ▸ Google.'],
  off: ['Google cannot be connected here yet', 'This server cannot reach its connections yet. Open the Suslik app and connect Google there: Settings ▸ Connections ▸ Google.'],
};
const GOOGLE_CONSENT = 'https://accounts.google.com/';
// The account the setup page links: a nickname as the apps' own (a-z, 0-9, _).
export const SETUP_GOOGLE_LABEL = 'personal';

/**
 * The setup page's "Sign in with Google" (setup/src/services.js): public, authorised by a one-time link the setup
 * driver published in the setup status (scripts/setup_boot.py connect_links), never by the setup code. It starts
 * "Link account" with this server's own callback, as the apps' `via: "server"` does, and sends the browser on to
 * Google's consent; `parts` (gmail, calendar, contacts) are the services the person chose. The link is spent only
 * once Google's page is ready, so a refusal (no client yet, the address not in the client) can be fixed and tried
 * again; the page that says so names the app's Google page, where every other way to connect is.
 */
export function registerGoogleSetupLink (app, connect, links) {
  const page = (reply, status, heading, text) => {
    const { html, styleHash } = messagePage({ title: heading, heading, text, button: { label: 'Open Suslik', href: 'suslik://settings/google-setup' } });
    return reply
      .code(status)
      .header('Content-Security-Policy', `default-src 'none'; style-src 'sha256-${styleHash}'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`)
      .header('Referrer-Policy', 'no-referrer')
      .header('Cache-Control', 'no-store')
      .header('X-Content-Type-Options', 'nosniff')
      .type('text/html; charset=utf-8')
      .send(html);
  };
  app.get('/api/v1/connect/google/from-setup', async (req, reply) => {
    const q = req.query && typeof req.query === 'object' ? req.query : {};
    const token = typeof q.t === 'string' ? q.t : '';
    if (!links || !links.valid(token, 'google')) return page(reply, 400, ...GOOGLE_SETUP_PAGES.used);
    if (!connect?.enabled) return page(reply, 503, ...GOOGLE_SETUP_PAGES.off);
    const asked = typeof q.parts === 'string' ? q.parts.split(',') : [];
    const parts = GOOGLE_PARTS.filter((p) => asked.includes(p));
    let login;
    try {
      login = await connect.startGoogle({ label: SETUP_GOOGLE_LABEL, via: 'server', ...(parts.length ? { parts } : {}) });
    } catch (e) {
      if (!(e instanceof ConnectError)) throw e;
      return page(reply, 400, 'Google cannot be connected yet', e.message);
    }
    if (!login?.url || !login.url.startsWith(GOOGLE_CONSENT) || !links.use(token, 'google')) return page(reply, 400, ...GOOGLE_SETUP_PAGES.used);
    return reply.code(302).header('Location', login.url).header('Referrer-Policy', 'no-referrer').header('Cache-Control', 'no-store').send();
  });
}

/** Google's answer to "Link account" (public: the browser that approved has no session; the sign-in's `state` is). */
export function registerGoogleCallback (app, connect, { returnLink = 'suslik://settings/google-setup' } = {}) {
  app.get('/api/v1/connect/google/callback', async (req, reply) => {
    let outcome = 'error';
    try {
      outcome = connect?.enabled ? await connect.googleAnswer(req.query) : 'error';
    } catch {
      outcome = 'error';
    }
    const [heading, text] = GOOGLE_ANSWER_PAGES[outcome] || GOOGLE_ANSWER_PAGES.error;
    const { html, styleHash } = messagePage({ title: heading, heading, text, button: { label: 'Back to Suslik', href: returnLink } });
    return reply
      .code(outcome === 'ok' ? 200 : 400)
      .header('Content-Security-Policy', `default-src 'none'; style-src 'sha256-${styleHash}'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`)
      .header('Referrer-Policy', 'no-referrer')
      .header('Cache-Control', 'no-store')
      .header('X-Content-Type-Options', 'nosniff')
      .type('text/html; charset=utf-8')
      .send(html);
  });
}
