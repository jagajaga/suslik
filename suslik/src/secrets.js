// SPDX-License-Identifier: AGPL-3.0-only

// Settings → Secrets in the apps (what the secrets web panel shows, changeable from the macOS and Android apps too):
// API keys, Google accounts, Slack workspaces, the payment card
// and limits, and the assistant's self-administration requests, as on the web panel.
//
// The web panel (the bot's secrets-panel/app.py) stays the only way to them. This module talks to its internal JSON
// API (port 8001 on the auth-gateway network, bearer token from the host in keys/secrets-panel.token) and never reads
// secrets.env, the panel's staged values or the host's state. It holds no secret: answers are redacted by the panel
// and reduced here again to the documented fields (a field the panel adds does not reach the apps until it is listed
// here). A change is a request signed on the device by a P-256 key that the keystore (Android) or the Secure Enclave
// (Mac) uses only right after a biometric or passcode check; this module checks the signature (to fail fast, rate-limit
// guessing and warn the owner), the panel only stages it, and the host checks it again and applies it
// (selfadmin/appops.py). Request bodies (a secret, a card) are never logged, cached or kept here; every accepted
// change puts a notification with a card in the owner's inbox as a tripwire. Contract: docs/API.md "Secrets".
import crypto from 'node:crypto';
import fs from 'node:fs';

export class SecretsError extends Error {
  constructor (status, code, message, extra = {}) { super(message); this.status = status; this.code = code; this.extra = extra; }
}

const ID = /^[a-f0-9]{16,32}$/;
const PENDING_ID = /^[a-f0-9]{16,24}$/;
const NONCE = /^[A-Za-z0-9_-]{16,64}$/;
const B64 = /^[A-Za-z0-9+/=]+$/;
const KEY = /^[A-Z][A-Z0-9_]{0,99}$/;
const LABEL = /^[a-z][a-z0-9_]{0,15}$/;
export const WINDOW_MS = 5 * 60_000;          // a signed request is good for 5 minutes (the host's window too)
const MAX_PAYLOAD = 24_000;
const HELD_MS = 10 * 60_000;
const MAX_SECRET = 4096;
const TYPED_MAX = 400;                         // the backup key's groups typed back, as JSON (scripts/backup_key.py parse_typed)

/** What each change does, whether it needs the device's signature, and how the tripwire names it (never a value). */
export const OPS = {
  'device.enroll': { signed: 'self', say: (a) => `A new device key was set up (“${clean(a.name) || 'device'}”)` },
  'device.forget': { say: () => 'A device key was removed' },
  'secret.set': { say: (a) => `${keyName(a.key)} was set` },
  'secret.clear': { say: (a) => `${keyName(a.key)} was cleared` },
  'google.client': { say: () => 'Your Google OAuth client was set' },
  'google.unlink': { say: (a) => `Google account “${labelName(a.label)}” was unlinked` },
  'slack.unlink': { say: (a) => `Slack workspace “${labelName(a.label)}” was unlinked` },
  'grant.revoke': { say: () => 'An “always allow” permission was removed' },
  'card.save': { say: () => 'The payment card was replaced' },
  'card.delete': { say: () => 'The payment card was deleted (payments are off)' },
  'pay.save': { say: (a) => `Payment settings were changed${a.card ? ' and the card was replaced' : ''}` },
  'pay.limits': { say: () => 'Payment limits were changed' },
  'pay.on': { say: () => 'Payments were switched ON' },
  'pay.off': { signed: false, say: () => 'Payments were switched off' },
  'approval.approve': { say: (a) => `The assistant's request ${idName(a.id)} was approved` },
  'approval.always': { say: (a) => `The assistant's request ${idName(a.id)} was approved, and its kind is now always allowed` },
  'approval.deny': { signed: false, say: (a) => `The assistant's request ${idName(a.id)} was denied` },
  'selfadmin.lock': { signed: false, say: () => 'Self-administration was locked' },
  'connector.approve': { connector: true, say: (a) => `Connector proposal ${proposalName(a.id)} was approved` },
  'connector.on': { connector: true, say: (a) => `Connector ${connectorName(a.id)} was turned on` },
  'connector.delete': { connector: true, say: (a) => `Connector ${connectorName(a.id)} was deleted${a.data === 'forget' ? ' with its memory' : ''}` },
  // An add-on of the owner's back to the version before its last update (scripts/addons.py): the digest is that version's.
  'addon.rollback': { connector: true, say: (a) => `Add-on ${connectorName(a.id)} was rolled back to its earlier version` },
  // The backup key (Settings ▸ Backups; scripts/backup_page.py): the connector answers the export once per signed id, this
  // server gives it only to the device that signed, and keeps it nowhere (not in `settled`, not as an Idempotency-Key
  // answer: idempotency.js). The groups typed to confirm it come beside the signed payload, never in it, so nothing of the
  // key reaches the host. `asked`: what the notification says while the change waits. No sentence says the key was shown.
  'backup.key.export': { connector: true, backupKey: true, say: () => 'The backup key was requested', asked: 'The backup key was requested' },
  'backup.key.confirm': { connector: true, backupKey: true, say: () => 'The backup key was confirmed', asked: 'Backup key confirmation was requested' },
  // Where backups go (connect.js destInstruction): the secret key beside the signed request, its sha256 inside
  'backup.destination': { connector: true, say: () => 'Where backups go was changed', asked: 'A change of where backups go was requested' },
  // A copy of the backup, the owner's own add-on (scripts/copies_page.py): on binds the place's sign-in he saw (head),
  // pausing it (lowers protection) is signed here too; removing is connector.delete. Only the id and the 12-hex head are signed; nothing of the sign-in.
  'backup.copy.on': { connector: true, copy: true, say: (a) => `The copy ${copyName(a.id)} was turned on` },
  'backup.copy.pause': { connector: true, copy: true, say: (a) => `The copy ${copyName(a.id)} was paused` },
  'selfadmin.unlock': { say: () => 'Self-administration was unlocked' },
};

/** A copy's id in a sentence: its id itself (my-copy-dropbox), never more. */
function copyName (id) {
  return /^my-copy-[a-z]+(-[2-9])?$/.test(String(id ?? '')) ? String(id) : '';
}

/** backup.destination's instruction head: the first 12 hex of sha256 over the signed endpoint, bucket, access key id and
 * secret key hash (connect.js destInstruction; selfadmin/connectapi.py dest_head computes the same). */
export function destHead (endpoint, bucket, accessKey, secretHash) {
  return crypto.createHash('sha256').update([endpoint, bucket, accessKey, secretHash].join('\n'), 'utf8').digest('hex').slice(0, 12);
}

/** All that an error about the backup key may say, by the connector's code: nothing of its text, which could hold the key. */
const KEY_ERRORS = {
  not_text: 'The backup key isn\'t one line of plain characters, so the apps can\'t show it.',
  no_key: 'There is no backup key on this server yet.',
  unreadable: 'The backup key can\'t be read on the server just now.',
  replayed: 'This request was used already. Confirm a new one.',
  not_recorded: 'The server couldn\'t record that this request was used, so the key wasn\'t shown. Try again later.',
  wrong_group: 'Those groups don\'t match the backup key. Check your copy and try again.',
  not_enabled: 'This server can\'t show its backup key in the app.',
  connector_unreachable: 'The server could not reach its connector; try again in a minute.',
  failed: 'The backup key couldn\'t be handled just now. Try again.',
};

function clean (s) { return String(s ?? '').replace(/[^\p{L}\p{N} .()'_-]/gu, '').slice(0, 40); }
function keyName (k) { return KEY.test(String(k)) ? String(k) : 'A secret'; }
function labelName (l) { return LABEL.test(String(l)) ? String(l) : '?'; }
function connectorName (i) { return /^[a-z][a-z0-9-]{0,23}$/.test(String(i)) ? String(i) : '?'; }
function proposalName (i) { return /^p[a-f0-9]{16}$/.test(String(i)) ? String(i).slice(0, 9) : '?'; }
function idName (i) { return PENDING_ID.test(String(i)) ? String(i).slice(0, 8) : ''; }

/** The id the host gives a device key: the first 16 hex of SHA-256 over its SPKI (selfadmin/appops.py fingerprint). */
export function keyId (keyB64) {
  return crypto.createHash('sha256').update(Buffer.from(keyB64, 'base64')).digest('hex').slice(0, 16);
}

/** True when sigB64 (DER ECDSA) is keyB64's (SPKI, P-256) signature over payload's UTF-8 bytes. */
export function verifySignature (payload, keyB64, sigB64) {
  try {
    const key = crypto.createPublicKey({ key: Buffer.from(keyB64, 'base64'), format: 'der', type: 'spki' });
    if (key.asymmetricKeyType !== 'ec' || key.asymmetricKeyDetails?.namedCurve !== 'prime256v1') return false;
    return crypto.verify('sha256', Buffer.from(payload, 'utf8'), { key, dsaEncoding: 'der' }, Buffer.from(sigB64, 'base64'));
  } catch {
    return false;
  }
}

/** Sliding-window counters (per process; the host has its own limits on wrong codes). */
export class Limiter {
  constructor (now = () => Date.now()) { this.now = now; this.hits = new Map(); }
  /** 0 when allowed (and counted), else ms until the next one would be. */
  take (bucket, limit, windowMs, count = true) {
    const t = this.now();
    const list = (this.hits.get(bucket) || []).filter((x) => t - x < windowMs);
    if (list.length >= limit) { this.hits.set(bucket, list); return windowMs - (t - list[0]); }
    if (count) list.push(t);
    this.hits.set(bucket, list);
    if (this.hits.size > 2000) for (const [k, v] of this.hits) if (!v.length || t - v[v.length - 1] > 3_600_000) this.hits.delete(k);   // bounded: per-address buckets
    return 0;
  }
}

export const LIMITS = {
  writes: [[10, 60_000], [60, 3_600_000]],     // signed or not, every change
  enroll: [[3, 15 * 60_000]],                  // setting a device up spends one of the owner's 5 code tries on the host
  failures: [[10, 3_600_000]],                 // bad or missing signatures: after 10 in an hour, no change is taken
};

/** The panel's internal API (secrets-panel/app.py InternalHandler). */
export class PanelClient {
  constructor ({ url, tokenFile, fetchImpl = globalThis.fetch, timeoutMs = 15_000 }) {
    this.url = String(url || '').replace(/\/+$/, '');
    this.tokenFile = tokenFile;
    this.fetch = fetchImpl;
    this.timeoutMs = timeoutMs;
  }

  get enabled () { return !!this.url; }

  token () {
    try { return fs.readFileSync(this.tokenFile, 'utf8').trim(); } catch { return ''; }
  }

  async call (path, { method = 'GET', body = null, raw = false } = {}) {
    let r;
    try {
      r = await this.fetch(`${this.url}${path}`, {
        method, signal: AbortSignal.timeout(this.timeoutMs),
        headers: { authorization: `Bearer ${this.token()}`, ...(body ? { 'content-type': 'application/json' } : {}) },
        body: body ? JSON.stringify(body) : undefined,
      });
    } catch {
      throw new SecretsError(503, 'panel_unreachable', 'The secrets panel is not reachable right now');
    }
    if (r.status === 401) throw new SecretsError(503, 'panel_unreachable', 'The secrets panel refused this server (its token is not set up)');
    if (raw && r.ok) return { status: r.status, type: r.headers.get('content-type') || 'application/octet-stream', body: Buffer.from(await r.arrayBuffer()) };
    const json = await r.json().catch(() => null);
    return { status: r.status, json };
  }
}

const pick = (o, keys) => Object.fromEntries(keys.filter((k) => o && o[k] !== undefined).map((k) => [k, o[k]]));
const str = (v) => (v == null ? null : String(v));
const num = (v) => (Number.isFinite(Number(v)) ? Number(v) : 0);
const result = (r) => (r && typeof r === 'object' ? { ok: r.ok === true, message: String(r.message || ''), at: num(r.at) } : null);
const changed = (c) => (c && typeof c === 'object' ? { at: num(c.at), by: String(c.by || '') } : null);
const apply = (a) => (a && typeof a === 'object' && a.state
  ? { state: String(a.state), keys: (a.keys || []).map(String).filter((k) => KEY.test(k)), at: num(a.at), message: String(a.message || '') }
  : null);

/** The overview, reduced to the documented fields: names, set, last 4, hints; never a value. */
export function shapeOverview (v, devices) {
  const g = v.google || {};
  const s = v.slack || {};
  return {
    generated: num(v.generated),
    panelUrl: str(v.panelUrl),
    secrets: (v.secrets || []).filter((x) => KEY.test(String(x?.key))).map((x) => ({
      key: String(x.key), label: String(x.label || ''), description: String(x.description || ''), required: !!x.required, set: !!x.set,
      last4: typeof x.last4 === 'string' && x.last4.length <= 4 && x.last4 ? x.last4 : null,
      kind: String(x.kind || 'secret'), restartsAssistant: x.restartsAssistant !== false,
      format: { hint: String(x.format?.hint || ''), pattern: String(x.format?.pattern || '') },
      changed: changed(x.changed),
    })),
    google: {
      configured: !!g.configured, scopes: (g.scopes || []).map(String), labelPattern: String(g.labelPattern || LABEL.source),
      labelHint: String(g.labelHint || ''), connectUrl: str(g.connectUrl), needs: (g.needs || []).map(String),
      lastResult: result(g.lastResult),
      accounts: (g.accounts || []).map((a) => ({
        label: String(a.label), email: String(a.email || ''), linked: !!a.linked, linkedAt: num(a.linkedAt),
        tokenKey: String(a.tokenKey || ''), reloginUrl: str(a.reloginUrl),
      })),
    },
    slack: {
      createAppUrl: str(s.createAppUrl), steps: (s.steps || []).map(String), notNeeded: String(s.notNeeded || ''),
      labelPattern: String(s.labelPattern || LABEL.source), labelHint: String(s.labelHint || ''),
      workspaces: (s.workspaces || []).map((w) => ({
        label: String(w.label), linked: !!w.linked, team: String(w.team || ''), user: String(w.user || ''),
        linkedAt: num(w.linkedAt), scopes: num(w.scopes), canWrite: !!w.canWrite, lastResult: result(w.lastResult),
        connectUrl: str(w.connectUrl), keys: pick(w.keys || {}, ['userToken', 'clientId', 'clientSecret']),
      })),
    },
    apply: v.apply && typeof v.apply === 'object'
      ? { state: String(v.apply.state || ''), at: num(v.apply.at), keys: (v.apply.keys || []).map(String), message: String(v.apply.message || ''), source: String(v.apply.source || '') }
      : null,
    devices: devices.map((d) => ({ id: String(d.id), name: String(d.name || ''), enrolled: num(d.enrolled) })),
    // a server without the web panel (connect.js LocalPanel) publishes its API keys only: show only those pages
    ...(Array.isArray(v.only) ? { only: v.only.map(String).filter((x) => /^[a-z]{1,20}$/.test(x)) } : {}),
    stepUp: { windowSec: WINDOW_MS / 1000, unsigned: Object.keys(OPS).filter((op) => OPS[op].signed === false), enroll: 'totp' },
  };
}

export function shapePayments (v) {
  const c = v.card;
  return {
    published: !!v.published, enabled: !!v.enabled,
    card: c ? { brand: String(c.brand || ''), last4: String(c.last4 || '').replace(/\D/g, '').slice(-4), exp: String(c.exp || ''), hasName: !!c.hasName, hasAddress: !!c.hasAddress, updatedAt: num(c.updatedAt) } : null,
    limits: { perPayment: str(v.limits?.perPayment), monthly: str(v.limits?.monthly), currency: String(v.limits?.currency || 'EUR') },
    spent: String(v.spent ?? '0'),
    lastChange: result(v.lastChange),
    attempts: (v.attempts || []).map((x) => pick(x, ['at', 'ref', 'site', 'amount', 'currency', 'result', 'why', 'whyText'])),
  };
}

export function shapeSelfadmin (v) {
  if (!v.published) return { published: false };
  return {
    published: true, enabled: !!v.enabled, locked: !!v.locked, mode: String(v.mode || 'totp'), enrolled: !!v.enrolled,
    pending: (v.pending || []).filter((p) => PENDING_ID.test(String(p.id))).map((p) => ({
      ...pick(p, ['id', 'sentence', 'verb', 'args', 'reason', 'tier', 'risk', 'expires', 'digest', 'canAlways', 'error', 'summary', 'hasDiff', 'purchase']),
      diffUrl: p.hasDiff ? `/api/v1/secrets/selfadmin/${p.id}/diff` : null,
      shotUrl: p.purchase?.hasShot ? `/api/v1/secrets/selfadmin/${p.id}/shot` : null,
    })),
    grants: (v.grants || []).map((g) => pick(g, ['id', 'kind', 'uses', 'created'])),
    history: (v.history || []).map(String),
  };
}

function shapeState (r) {
  const out = { id: String(r.id), state: r.state === 'done' ? 'done' : 'waiting' };
  if (out.state === 'done') Object.assign(out, { ok: r.ok === true, message: String(r.message || ''), at: num(r.at) });
  if (out.state === 'done' && typeof r.code === 'string' && /^[a-z_]{1,30}$/.test(r.code)) out.code = r.code;
  const a = apply(r.apply);
  if (a) out.apply = a;
  return out;
}

export class Secrets {
  constructor ({ panel, panelUrl = '', forget = null, now = () => Date.now(), waitMs = 15_000, pollMs = 300, sleep = (ms) => new Promise((r) => setTimeout(r, ms)), notify = null, log = () => {}, limiter = null, applyConnector = null }) {
    this.panel = panel;
    this.panelUrl = panelUrl;
    // how the owner removes a device key he does not know: the host's shell with the web panel, the app without it
    this.forget = forget || ((id) => `remove its key on the server: scripts/selfadmin devices forget ${id}`);
    this.now = now;
    this.waitMs = waitMs;
    this.pollMs = pollMs;
    this.sleep = sleep;
    this.notify = notify;
    this.log = log;
    this.limiter = limiter || new Limiter(now);
    // The host (web panel or LocalPanel) verifies a signed connector change and says ok; this server then does it itself
    // (it alone is on the connector's network). `applyConnector(op, args)` returns a sentence or throws {code, message}.
    // A pasted token never goes to the host: it comes beside the signed payload (its sha256 is in the payload) and stays in
    // memory here, for HELD_MS, until the host's answer arrives. A restart forgets it: the answer is then `lost`.
    this.applyConnector = applyConnector;
    this.held = new Map();              // id → { op, args, secret, at } of a connector change waiting for the host's answer
    this.settled = new Map();           // id → { at, answer: Promise } its final answer, kept like the host's results (a day)
    this.sweeper = setInterval(() => this.sweep(), 60_000);
    this.sweeper.unref?.();
    this.nonces = new Map();            // nonce → when seen (one use; the host checks again)
    this.devicesCache = null;           // { at, list }
    this.warnedAt = 0;
  }

  get enabled () { return !!this.panel?.enabled; }

  async get (path) {
    const r = await this.panel.call(path);
    if (r.status !== 200 || !r.json || typeof r.json !== 'object') throw new SecretsError(502, 'panel_error', 'The secrets panel gave no usable answer');
    return r.json;
  }

  async devices (fresh = false) {
    if (!fresh && this.devicesCache && this.now() - this.devicesCache.at < 30_000) return this.devicesCache.list;
    const v = await this.get('/internal/v1/devices');
    const list = (v.devices || []).filter((d) => d && typeof d.key === 'string');
    this.devicesCache = { at: this.now(), list };
    return list;
  }

  /** device: the signed-in device asking (its id goes into every payload it signs). */
  async overview (device = null) {
    const [v, devices] = await Promise.all([this.get('/internal/v1/secrets'), this.devices(true)]);
    return { ...shapeOverview(v, devices), thisDevice: device };
  }

  async payments () { return shapePayments(await this.get('/internal/v1/payments')); }

  async selfadmin () { return shapeSelfadmin(await this.get('/internal/v1/selfadmin')); }

  /**
   * What the assistant asks to do, as an Inbox item with a push that opens the page where he approves it with his
   * fingerprint; gone from the Inbox once it is decided. `post(item)` → {id}, `dismiss(inboxId)`.
   */
  async announce ({ post, dismiss }) {
    const v = await this.selfadmin();
    if (!v.published) return;
    this.announced ||= new Map();       // request id → its Inbox item's id
    const waiting = new Set(v.pending.map((p) => p.id));
    for (const [id, item] of this.announced) {
      if (waiting.has(id)) continue;
      this.announced.delete(id);
      await dismiss(item);
    }
    for (const p of v.pending) {
      if (this.announced.has(p.id) || !(p.expires > this.now() / 1000)) continue;
      const s = p.summary || {};
      const change = [s.title, s.diffstat && `${s.diffstat} lines`, s.tests && `tests ${s.tests}`].filter(Boolean).join(' · ');
      const r = await post({
        title: p.verb === 'code.apply' && s.title ? `Approve: ${s.title}`.slice(0, 200) : `Approve: ${p.sentence || p.verb}`.slice(0, 200),
        body: [change, p.reason && `The assistant says: ${String(p.reason).slice(0, 300)}`, 'Open it to approve or deny it under Self-administration.'].filter(Boolean).join('\n\n'),
        kind: 'security', priority: 'high', target: 'suslik://settings/secrets', dedupeKey: `selfadmin-${p.id.slice(0, 8)}`, expiresAt: p.expires,
      });
      this.announced.set(p.id, r.id);
    }
  }

  async file (id, what) {
    if (!PENDING_ID.test(String(id))) throw new SecretsError(404, 'not_found', 'No such request');
    const r = await this.panel.call(`/internal/v1/selfadmin/${id}/${what}`, { raw: true });
    if (r.status !== 200 || !r.body) throw new SecretsError(404, 'not_found', `No ${what} for this request (decided, expired or none)`);
    return r;
  }

  /** device: the signed-in device that asks; only the one that signed a key export gets the key, once. */
  async state (id, device = null) {
    if (!ID.test(String(id))) throw new SecretsError(400, 'bad_request', 'bad request');
    const raw = await this.get(`/internal/v1/requests/${id}`);
    const out = shapeState(raw);
    if (out.state !== 'done') return out;
    this.sweep();
    if (this.settled.has(id)) return this.settled.get(id).answer;
    const held = this.held.get(id);
    if (!held) {
      // the host said ok to a connector change this server no longer holds (it restarted, or waited over HELD_MS): nothing was applied
      return raw.connector && out.ok ? { ...out, ok: false, message: 'The server restarted before this was applied; confirm it again.', code: 'lost' } : out;
    }
    if (held.op === 'backup.key.export' && (!device || device.id !== held.device)) return { id: out.id, state: 'waiting' };
    this.held.delete(id);
    const answer = this.settle(id, out, raw.connector, held);
    const kept = answer.then(({ key, ...rest }) => rest);       // the key is never kept: a later poll gets the rest only
    this.settled.set(id, { at: this.now(), answer: kept });
    kept.catch(() => this.settled.delete(id));     // an unexpected failure is not remembered: the next poll says `lost`
    return answer;
  }

  /** Forgets what is old: a held change after HELD_MS, a settled answer after a day, and all but the newest 500. */
  sweep () {
    const t = this.now();
    for (const [h, v] of this.held) if (t - v.at > HELD_MS) this.held.delete(h);
    for (const [h, v] of this.settled) if (t - v.at > 24 * 3_600_000 || this.settled.size > 500) this.settled.delete(h);
  }

  /** Does a connector change the panel verified, and only when the panel said ok and its instruction is the signed one. */
  async settle (id, out, instruction, { op, args, secret }) {
    if (!out.ok) return out;
    const want = OPS[op].backupKey ? { op }
      : op === 'backup.destination' ? { op, destHead: destHead(String(args.endpoint), String(args.bucket), String(args.accessKey), String(args.secretHash)) }
      : OPS[op].copy ? { op, id: String(args.id), ...(op === 'backup.copy.on' ? { head: String(args.head) } : {}) }
        : { op, id: String(args.id), ...(op === 'connector.delete' ? { data: args.data } : { digestHead: String(args.digest).slice(0, 12) }) };
    const got = instruction && typeof instruction === 'object' ? instruction : {};
    if (Object.keys(want).some((k) => got[k] !== want[k]) || Object.keys(got).some((k) => !(k in want))) {
      this.log(`secrets: ${op} ${id} refused (the panel's instruction is not the signed change)`);
      return { ...out, ok: false, message: 'The panel\'s answer does not match what you signed; nothing was changed.', code: 'mismatch' };
    }
    try {
      if (op === 'backup.key.export') {
        const done = await this.applyConnector(op, { request: id });      // the id that was signed and checked, from nowhere else
        this.log(`secrets: ${op} ${id} answered to its device`);
        return { ...out, message: String(done.message), key: done.key };
      }
      return { ...out, message: await this.applyConnector(op, secret ? { ...args, secret } : args) };
    } catch (e) {
      if (OPS[op].backupKey) {                // nothing of the error itself: its text could hold the key
        const code = Object.hasOwn(KEY_ERRORS, String(e?.code)) ? String(e.code) : 'failed';
        this.log(`secrets: ${op} ${id} refused (${code})`);
        return { ...out, ok: false, message: KEY_ERRORS[code], code };
      }
      if (typeof e?.code !== 'string' || typeof e?.message !== 'string') throw e;
      this.log(`secrets: ${op} ${id} refused (${e.code})`);
      return { ...out, ok: false, message: e.message, code: /^[a-z_]{1,30}$/.test(e.code) ? e.code : 'refused' };
    }
  }

  limit (bucket) {
    for (const [n, w] of LIMITS[bucket]) {
      const wait = this.limiter.take(`${bucket}:${w}`, n, w, false);
      if (wait) throw new SecretsError(429, 'rate_limited', 'Too many changes; try again later', { retryAfterSec: Math.ceil(wait / 1000) });
    }
    for (const [n, w] of LIMITS[bucket]) this.limiter.take(`${bucket}:${w}`, n, w);
  }

  /** A signature that did not check: counted, and the owner warned at most every 10 minutes. */
  async refuse (device, code, message) {
    this.limiter.take(`failures:${LIMITS.failures[0][1]}`, LIMITS.failures[0][0], LIMITS.failures[0][1]);
    this.log(`secrets: refused ${code} device=${device.id}`);
    if (this.notify && this.now() - this.warnedAt > 10 * 60_000) {
      this.warnedAt = this.now();
      await this.tell(device, `A change to your secrets was refused (${code})`,
        `${device.name} (device ${device.id}) sent a change that was not signed by a set-up device key. Nothing was changed.`, `secrets:refused:${Math.floor(this.now() / 600_000)}`);
    }
    throw new SecretsError(401, code, message);
  }

  /**
   * Checks a signed change, hands it to the panel and waits up to waitMs for the host's answer.
   * device: { id, name } of the signed-in device that carries it.
   */
  async submit (device, body) {
    const b = body || {};
    if (typeof b.payload !== 'string' || !b.payload.length || b.payload.length > MAX_PAYLOAD) throw new SecretsError(400, 'bad_request', 'bad request');
    if (typeof b.key !== 'string' || b.key.length < 40 || b.key.length > 400 || !B64.test(b.key)) throw new SecretsError(400, 'bad_request', 'bad request');
    if (b.sig != null && (typeof b.sig !== 'string' || b.sig.length < 8 || b.sig.length > 200 || !B64.test(b.sig))) throw new SecretsError(400, 'bad_request', 'bad request');
    let p;
    try { p = JSON.parse(b.payload); } catch { throw new SecretsError(400, 'bad_request', 'bad request'); }
    if (!p || typeof p !== 'object' || !ID.test(String(p.id)) || typeof p.args !== 'object' || p.args === null || Array.isArray(p.args)) {
      throw new SecretsError(400, 'bad_request', 'bad request');
    }
    if (!Object.hasOwn(OPS, p.op)) throw new SecretsError(400, 'unknown_op', `Unknown change '${String(p.op).slice(0, 40)}'`, { ops: Object.keys(OPS) });
    const op = OPS[p.op];
    // A pasted token (connector.approve) comes beside the signed payload, never in it and never to the host: the payload
    // holds only its sha256 (`secretHash`), which this server checks before it keeps the token in memory.
    let secret = '';
    if (b.secret !== undefined && (!['connector.approve', 'backup.key.confirm', 'backup.destination'].includes(p.op) || typeof b.secret !== 'string' || !b.secret || b.secret.length > MAX_SECRET)) throw new SecretsError(400, 'bad_request', 'bad request');
    if (op.connector && !this.applyConnector) throw new SecretsError(501, 'not_enabled', 'Connectors are not set up on this server');
    if (p.op === 'connector.approve') {
      if (Object.hasOwn(p.args, 'secret')) throw new SecretsError(400, 'bad_request', 'The token goes beside the signed request (secret), not inside it');
      if ((b.secret !== undefined) !== (p.args.secretHash !== undefined)) throw new SecretsError(400, 'bad_secret', 'The token and its hash must come together');
      if (b.secret !== undefined) {
        secret = b.secret;
        if (!/^[a-f0-9]{64}$/.test(String(p.args.secretHash)) || crypto.createHash('sha256').update(secret, 'utf8').digest('hex') !== p.args.secretHash) {
          throw new SecretsError(400, 'bad_secret', 'The token is not the one you confirmed; nothing was changed');
        }
      }
    }
    if (p.op === 'backup.destination') {
      // the secret key comes beside the signed request, never in it: the request holds its sha256, checked here
      if (Object.hasOwn(p.args, 'secret') || Object.hasOwn(p.args, 'secretKey')) throw new SecretsError(400, 'bad_request', 'The secret key goes beside the signed request (secret), not inside it');
      if (typeof b.secret !== 'string' || !/^[a-f0-9]{64}$/.test(String(p.args.secretHash)) ||
          crypto.createHash('sha256').update(b.secret, 'utf8').digest('hex') !== p.args.secretHash) {
        throw new SecretsError(400, 'bad_secret', 'The secret key is not the one you confirmed; nothing was changed');
      }
      secret = b.secret;
    }
    if (op.backupKey) {
      if (Object.keys(p.args).length) throw new SecretsError(400, 'bad_request', 'The backup key\'s changes have no arguments');
      if (p.op === 'backup.key.confirm') {
        if (typeof b.secret !== 'string' || b.secret.length > TYPED_MAX) throw new SecretsError(400, 'bad_request', 'Send the groups you typed beside the signed request (secret)');
        secret = b.secret;
      }
    }
    if (p.device !== device.id) throw new SecretsError(403, 'wrong_device', 'This change was signed for another signed-in device');
    if (!Number.isInteger(p.ts) || Math.abs(this.now() - p.ts) > WINDOW_MS) throw new SecretsError(400, 'step_up_expired', 'This confirmation is too old; confirm again');
    if (!NONCE.test(String(p.nonce))) throw new SecretsError(400, 'bad_request', 'bad request');
    if (this.limiter.take(`failures:${LIMITS.failures[0][1]}`, LIMITS.failures[0][0], LIMITS.failures[0][1], false)) {
      throw new SecretsError(429, 'rate_limited', 'Too many refused changes; try again later', { retryAfterSec: 3600 });
    }
    this.limit(p.op === 'device.enroll' ? 'enroll' : 'writes');
    if (op.signed === 'self') {
      if (!/^[0-9]{6}$/.test(String(p.args.code ?? ''))) throw new SecretsError(400, 'bad_request', 'Setting a device up needs the 6-digit code of your authenticator');
      if (!b.sig || !verifySignature(b.payload, b.key, b.sig)) await this.refuse(device, 'step_up_invalid', 'The request is not signed by the key it brings');
    } else if (op.signed === false && !b.sig) {
      // takes power away (payments off, deny, lock): no signature needed, as on the web panel
    } else {
      if (!b.sig) await this.refuse(device, 'step_up_required', 'Confirm on this device first (fingerprint, face or passcode)');
      let enrolled = (await this.devices()).some((d) => d.key === b.key);
      if (!enrolled) enrolled = (await this.devices(true)).some((d) => d.key === b.key);
      if (!enrolled) await this.refuse(device, 'device_not_enrolled', 'This device is not set up for changes; set it up with your authenticator code first');
      if (!verifySignature(b.payload, b.key, b.sig)) await this.refuse(device, 'step_up_invalid', 'The confirmation does not match this change; confirm again');
    }
    const t = this.now();
    for (const [n, at] of this.nonces) if (t - at > 2 * WINDOW_MS) this.nonces.delete(n);
    if (this.nonces.has(p.nonce)) throw new SecretsError(409, 'replayed', 'This confirmation was used already');
    this.nonces.set(p.nonce, t);

    let mine = false;
    if (op.connector) {
      this.sweep();
      if (!this.held.has(p.id) && !this.settled.has(p.id)) {
        this.held.set(p.id, { op: p.op, args: p.args, secret, device: device.id, at: t });
        mine = true;
      }
    }
    const sent = await this.panel.call('/internal/v1/requests', {
      method: 'POST', body: { payload: b.payload, key: b.key, ...(b.sig ? { sig: b.sig } : {}), device: device.id, device_name: String(device.name || '').slice(0, 80) },
    });
    if (sent.status !== 202 && mine) this.held.delete(p.id);
    if (sent.status === 409) throw new SecretsError(409, 'replayed', 'This change was sent already');
    if (sent.status !== 202) throw new SecretsError(sent.status === 400 ? 400 : 502, sent.status === 400 ? 'bad_request' : 'panel_error', String(sent.json?.error || 'The secrets panel did not take the change'));
    this.log(`secrets: ${p.op} ${p.id} staged device=${device.id}`);

    let out = { id: p.id, state: 'waiting' };
    for (let waited = 0; waited < this.waitMs; waited += this.pollMs) {
      await this.sleep(this.pollMs);
      out = await this.state(p.id, device).catch(() => out);
      if (out.state === 'done') break;
    }
    this.log(`secrets: ${p.op} ${p.id} ${out.state}${out.state === 'done' ? ` ok=${out.ok}` : ''}`);
    // a proposal that changed after the owner read it: not approved, and the app says so with a code it can act on
    if (out.state === 'done' && !out.ok && out.code === 'stale') throw new SecretsError(409, 'stale', out.message);
    if (out.state !== 'done' || out.ok) {
      const what = out.state !== 'done' && op.asked ? op.asked : op.say(p.args);
      // no clock time in the sentence: the Inbox item carries when it came, for the app to show in his zone
      await this.tell(device, `🔐 ${what}`,
        `${what} from ${device.name} (device ${device.id}, key ${keyId(b.key)})${out.state === 'done' ? '' : ', waiting for the server'}.\n\n` +
        `Not you? Sign that device out in Settings → Devices, then ${this.forget(keyId(b.key))}.`,
        `secrets:${p.id}`);
    }
    if (p.op === 'backup.key.export') return out;
    const { key, ...rest } = out;           // only an export's answer may have one
    return rest;
  }

  async tell (device, title, text, dedupeKey) {
    if (!this.notify) return;
    try {
      const options = [{ id: 'me', label: 'It was me' }];
      if (/^https:\/\//.test(this.panelUrl)) options.push({ id: 'panel', label: 'Open the web panel', url: this.panelUrl });
      await this.notify(1, {
        title: title.slice(0, 200), body: text, kind: 'security', priority: 'high', dedupeKey,
        card: { kind: 'buttons', title: title.slice(0, 100), text, options },
      });
    } catch (e) {
      this.log(`secrets: notification failed: ${e.message}`);
    }
  }
}

/** /api/v1/secrets… for the owner's signed-in devices. */
export function registerSecrets (api, secrets) {
  const run = (fn) => async (req, reply) => {
    reply.header('cache-control', 'no-store');
    try {
      if (!secrets?.enabled) throw new SecretsError(501, 'not_enabled', 'Secrets are not set up on this server');
      if (req.device.user_id !== 1) throw new SecretsError(403, 'owner_only', 'Only the owner can see or change secrets');
      return await fn(req, reply);
    } catch (e) {
      if (!(e instanceof SecretsError)) throw e;
      if (e.extra.retryAfterSec) reply.header('retry-after', e.extra.retryAfterSec);
      return reply.code(e.status).send({ error: e.message, code: e.code, ...e.extra });
    }
  };
  const me = (req) => ({ id: req.device.id, name: String(req.device.name || 'device') });
  api.get('/api/v1/secrets', run((req) => secrets.overview(me(req))));
  api.get('/api/v1/secrets/payments', run(() => secrets.payments()));
  api.get('/api/v1/secrets/selfadmin', run(() => secrets.selfadmin()));
  for (const what of ['diff', 'shot']) {
    api.get(`/api/v1/secrets/selfadmin/:id/${what}`, run(async (req, reply) => {
      const f = await secrets.file(req.params.id, what);
      return reply.type(what === 'diff' ? 'text/plain; charset=utf-8' : 'image/png').send(f.body);
    }));
  }
  api.post('/api/v1/secrets/changes', { bodyLimit: 64 * 1024 }, run((req) => secrets.submit(me(req), req.body)));
  api.get('/api/v1/secrets/changes/:id', run((req) => secrets.state(req.params.id, me(req))));
}
