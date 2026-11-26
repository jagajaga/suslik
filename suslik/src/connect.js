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
import { keyId } from './secrets.js';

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
    blurb: "Import your WhatsApp chats from your Google Drive backup into Suslik's memory. Needs your backup's 64-digit key and a Google sign-in; nothing is sent to WhatsApp.",
    needs: ['WHATSAPP_DECRYPTION_KEY'], needsText: "Needs your backup's 64-digit key",
    start: ['email', 'numbers'], input: [['token']],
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
const KEY = /^[A-Z][A-Z0-9_]{0,99}$/;
const HTTPS = /^https:\/\/[^\s]+$/;
// Telegram's login link (the QR code's text): opened on the device Telegram runs on, it asks to log the server in
const TG_LOGIN = /^tg:\/\/login\?token=[A-Za-z0-9_=-]{8,512}$/;
const HISTORY_STATES = new Set(['importing', 'done', 'failed']);
const FINAL = new Set(['done', 'failed', 'cancelled']);
const historyOf = (state, message, at = 0) => ({ state, message: String(message || ''), at: Number(at) || 0 });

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
  return out;
}

const num = (v) => (Number.isFinite(Number(v)) ? Number(v) : 0);

/** A sign-in as the apps see it: the documented fields only. */
export function shapeLogin (l) {
  if (!l || typeof l !== 'object' || !LOGIN_STATES.has(l.state)) return null;
  const out = { id: String(l.id), state: l.state, message: String(l.message || ''), at: num(l.at) };
  if (l.state === 'open_url' || (l.url && HTTPS.test(String(l.url)))) {
    if (typeof l.url === 'string' && HTTPS.test(l.url)) out.url = l.url;
  }
  if (l.state === 'qr' && l.qr && Array.isArray(l.qr.rows) && l.qr.rows.every((r) => typeof r === 'string' && /^[01]+$/.test(r) && r.length === l.qr.rows.length)) {
    out.qr = { size: l.qr.rows.length, rows: l.qr.rows };
    out.expires = num(l.expires);
  }
  if (l.state === 'qr' && typeof l.link === 'string' && TG_LOGIN.test(l.link)) out.link = l.link;
  if (l.state === 'password') out.hint = String(l.hint || '');
  return out;
}

/** The six connections from the connector's state (docs/API.md "Connections"). */
export function connections (st) {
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
      if (imp && HISTORY_STATES.has(imp.state)) history = historyOf(imp.state, imp.message, imp.at);
      else if (connected) history = historyOf('done', 'Imported; new messages daily');
      else if (busy?.id === id || running) history = historyOf('connecting', 'Connecting');
      else history = historyOf('off', 'Not imported');
    }
    return { id, title: TITLE[id], blurb: SPEC[id].blurb, kind: SPEC[id].kind, history, needsKeys: needs.map((key) => ({ key, label: label(key) })), state, detail, needs, module, accounts, login };
  });
}

// More connectors (docs/API.md "More connectors"): the connector's catalog beyond the six connections, passed on with
// the documented fields only. Values never come back from the connector; this checks the shapes anyway.
const MORE_ID = /^[a-z][a-z0-9-]{0,23}$/;
const MORE_KINDS = new Set(['form', 'keys']);
const MORE_STATES = new Set(['off', 'connected', 'waiting', 'failed', 'unavailable']);
const CUSTOM_TIMEOUT_MS = 120_000;   // the connector checks a new server from both sides and restarts its proxy
const text = (v, max = 500) => String(v ?? '').slice(0, max);

function shapeField (f) {
  if (!f || typeof f !== 'object' || !/^[a-z][a-zA-Z0-9_]{0,31}$/.test(String(f.name))) return null;
  return { name: String(f.name), label: text(f.label, 80), secret: f.secret === true, placeholder: text(f.placeholder, 80),
    pattern: text(f.pattern, 300), hint: text(f.hint, 160) };
}

function shapeConnector (c) {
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
  };
}

export class Connect {
  constructor ({ client, notify = null, log = () => {} }) {
    this.client = client;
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
        await this.tell(c.id, 'import', c.history.at, c.id === 'telegram' ? 'Your Telegram history is imported' : 'Your WhatsApp history is imported',
          'New messages follow every day. Settings ▸ Memory import shows how much of it is in your memory yet.');
      }
    }
    const busy = st.busy && CONNECTIONS.includes(st.busy.id) ? { id: st.busy.id, message: String(st.busy.message || ''), at: num(st.busy.at) } : null;
    const more = shapeMore(st.more);
    return more ? { connections: list, busy, more } : { connections: list, busy };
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
 * Settings ▸ Secrets without the web panel: the internal JSON API secrets.js's PanelClient talks to
 * (secrets-panel/app.py InternalHandler), answered here with the connector as the store. secrets.js has checked the
 * owner, the device's signature and the rate limits before a change reaches `call`; here a device set-up is proven
 * with the owner's authenticator code (single use, as at sign-in), and keys go to the connector. Only API keys are
 * published (`only: ["keys"]`): no payments, Slack or self-administration without the panel.
 */
export class LocalPanel {
  constructor ({ client, auth, dataDir, now = () => Date.now(), log = () => {} }) {
    this.client = client;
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
    let changes = null;
    if (p.op === 'secret.set' || p.op === 'secret.clear') {
      if (!KEY.test(String(a.key))) return done(false, 'No such secret');
      changes = { [a.key]: p.op === 'secret.set' ? a.value : null };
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
      return reply.code(e.status).send({ error: e.message, code: e.code, ...e.extra });
    }
  };
  api.get('/api/v1/connect', run(() => connect.overview()));
  api.put('/api/v1/connect/:id/module', run((req) => connect.module(req.params.id, req.body?.on)));
  api.post('/api/v1/connect/:id/login', { bodyLimit: 16 * 1024 }, run((req) => connect.startLogin(req.params.id, req.body)));
  api.get('/api/v1/connect/:id/login', run((req) => connect.login(req.params.id)));
  api.delete('/api/v1/connect/:id/login', run((req) => connect.cancel(req.params.id)));
  api.post('/api/v1/connect/google/code', { bodyLimit: 16 * 1024 }, run((req) => connect.give('google', req.body, 'code')));
  api.post('/api/v1/connect/whatsapp/token', { bodyLimit: 16 * 1024 }, run((req) => connect.give('whatsapp', req.body, 'token')));
  api.post('/api/v1/connect/telegram/password', { bodyLimit: 16 * 1024 }, run((req) => connect.give('telegram', req.body, 'password')));
  // More connectors (docs/API.md "More connectors")
  api.post('/api/v1/connect/more/:id', { bodyLimit: 16 * 1024 }, run((req) => connect.connectMore(req.params.id, req.body)));
  api.delete('/api/v1/connect/more/:id', run((req) => connect.disconnectMore(req.params.id, req.query?.account)));
  api.post('/api/v1/connect/custom', { bodyLimit: 16 * 1024 }, run((req) => connect.addCustom(req.body)));
  api.delete('/api/v1/connect/custom/:id', run((req) => connect.removeCustom(req.params.id)));
}
