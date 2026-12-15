// SPDX-License-Identifier: AGPL-3.0-only

// Push for devices whose app is not connected: Google (FCM HTTP v1) for Android, Apple (APNs, token auth) for iPhone.
//
// Privacy: a push carries no message content, only what happened and where
// ({ kind, chatId, messageId }); the app fetches the message itself over HTTPS. An iPhone needs a visible
// alert to be woken reliably, so its alert text is fixed and generic ("New reply"), never the message.

import crypto from 'node:crypto';
import fs from 'node:fs';
import http2 from 'node:http2';
import path from 'node:path';

const SCOPE = 'https://www.googleapis.com/auth/firebase.messaging';
const b64url = (buf) => Buffer.from(buf).toString('base64').replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_');

/** The first service-account key among the .json files in dir (by name), or null. */
export function loadServiceAccount (dir) {
  if (!dir) return null;
  let names;
  try { names = fs.readdirSync(dir); } catch { return null; }
  for (const name of names.filter((n) => n.endsWith('.json')).sort()) {
    try {
      const key = JSON.parse(fs.readFileSync(path.join(dir, name), 'utf8'));
      if (key.type === 'service_account' && key.client_email && key.private_key && key.project_id) return key;
    } catch { /* not this one */ }
  }
  return null;
}

export class FcmError extends Error {
  constructor (status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

/** Token is gone for good: the app was uninstalled, its data cleared, or the token rotated. */
function isDeadToken (status, code) {
  return status === 404 || code === 'UNREGISTERED' || (status === 400 && code === 'INVALID_ARGUMENT');
}

export class FcmSender {
  /**
   * @param key   service-account JSON (client_email, private_key, project_id, token_uri)
   * @param fetch injectable for tests
   * @param sleep injectable for tests
   */
  constructor ({ key, fetch = globalThis.fetch, clock = () => Date.now(), sleep = (ms) => new Promise((r) => setTimeout(r, ms)), log = () => {} }) {
    this.key = key;
    this.fetch = fetch;
    this.clock = clock;
    this.sleep = sleep;
    this.log = log;
    this.cached = null; // { token, expiresAt }
  }

  get projectId () { return this.key.project_id; }

  /** OAuth2 access token from a signed JWT, cached until a minute before it expires. */
  async accessToken (force = false) {
    const now = this.clock();
    if (!force && this.cached && this.cached.expiresAt - 60_000 > now) return this.cached.token;
    const iat = Math.floor(now / 1000);
    const aud = this.key.token_uri || 'https://oauth2.googleapis.com/token';
    const unsigned = `${b64url(JSON.stringify({ alg: 'RS256', typ: 'JWT' }))}.${b64url(JSON.stringify({ iss: this.key.client_email, scope: SCOPE, aud, iat, exp: iat + 3600 }))}`;
    const jwt = `${unsigned}.${b64url(crypto.sign('RSA-SHA256', Buffer.from(unsigned), this.key.private_key))}`;
    const res = await this.fetch(aud, {
      method: 'POST',
      headers: { 'content-type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams({ grant_type: 'urn:ietf:params:oauth:grant-type:jwt-bearer', assertion: jwt }).toString(),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok || !body.access_token) throw new FcmError(res.status, body.error || 'AUTH', `token exchange failed: ${res.status} ${body.error || ''}`.trim());
    this.cached = { token: body.access_token, expiresAt: now + (Number(body.expires_in) || 3600) * 1000 };
    return this.cached.token;
  }

  /**
   * Sends a high-priority data-only message. Resolves 'sent' or 'dead' (forget the token);
   * throws after retries for anything else. data values must be strings.
   */
  async send (token, data, { attempts = 4 } = {}) {
    const url = `https://fcm.googleapis.com/v1/projects/${encodeURIComponent(this.projectId)}/messages:send`;
    const message = { token, data, android: { priority: 'HIGH', ttl: '3600s' } };
    let refreshed = false;
    for (let attempt = 1; ; attempt++) {
      let status = 0, code = '', retryAfter = 0, errMsg = '';
      try {
        const res = await this.fetch(url, {
          method: 'POST',
          headers: { authorization: `Bearer ${await this.accessToken()}`, 'content-type': 'application/json' },
          body: JSON.stringify({ message }),
        });
        if (res.ok) return 'sent';
        status = res.status;
        const body = await res.json().catch(() => ({}));
        const details = (body.error && body.error.details) || [];
        code = (details.find((d) => d && d.errorCode) || {}).errorCode || (body.error && body.error.status) || '';
        errMsg = (body.error && body.error.message) || '';
        retryAfter = Number(res.headers.get('retry-after')) || 0;
      } catch (e) {
        if (e instanceof FcmError && e.status >= 400 && e.status < 500) throw e; // bad key: retrying will not help
        errMsg = e.message;
      }
      if (isDeadToken(status, code)) return 'dead';
      if (status === 401 && !refreshed) {
        refreshed = true;
        this.cached = null;
        continue;
      }
      const retriable = status === 0 || status === 429 || status >= 500;
      if (!retriable || attempt >= attempts) throw new FcmError(status, code, `fcm send failed: ${status} ${code} ${errMsg}`.trim());
      await this.sleep(retryAfter > 0 ? retryAfter * 1000 : 500 * 4 ** (attempt - 1));
    }
  }
}

export const APNS_TOPIC = 'me.jagajaga.suslik.ios';
const APNS_ID = /^[A-Z0-9]{10}$/;

/**
 * The APNs signing key and what goes with it, or { key: null, problem } when it is not (fully) set up.
 * keyFile: the .p8 Apple let the owner download once; keyId: its 10-character id; teamId: the developer team.
 */
export function loadApnsKey ({ keyFile = '', keyId = '', teamId = '', topic = '', sandbox = false } = {}) {
  if (!keyFile) return { key: null, problem: null };
  let pem;
  try { pem = fs.readFileSync(keyFile, 'utf8'); } catch { return { key: null, problem: `the key file ${keyFile} cannot be read` }; }
  try {
    const k = crypto.createPrivateKey(pem);
    if (k.asymmetricKeyType !== 'ec') return { key: null, problem: 'the key file is not an APNs (.p8) key' };
  } catch { return { key: null, problem: 'the key file is not an APNs (.p8) key' }; }
  keyId = String(keyId).trim().toUpperCase();
  teamId = String(teamId).trim().toUpperCase();
  if (!APNS_ID.test(keyId)) return { key: null, problem: 'SUSLIK_APNS_KEY_ID is not set to the 10-character key id' };
  if (!APNS_ID.test(teamId)) return { key: null, problem: 'SUSLIK_APNS_TEAM_ID is not set to the 10-character team id' };
  return { key: { pem, keyId, teamId, topic: topic || APNS_TOPIC, sandbox: !!sandbox }, problem: null };
}

/** An APNs device token as the iPhone reports it: hex, 32 bytes today (Apple says it may grow). */
export function isApnsToken (token) {
  return typeof token === 'string' && /^[0-9a-fA-F]{64,200}$/.test(token);
}

/**
 * What an iPhone gets for each kind. A new reply or a test is a visible alert with fixed words and the ids in custom
 * keys (the app opens the chat, and offers Reply and Mark as Read through the category); read, deleted and inbox are
 * background pushes the app uses to tidy its notifications.
 */
export function apnsMessage (data) {
  const chat = data.chatId ? `chat-${data.chatId}` : undefined;
  const alert = (body) => ({ pushType: 'alert', priority: 10, collapseId: chat, payload: {
    aps: { alert: { title: 'Suslik', body }, sound: 'default', ...(chat ? { 'thread-id': chat } : {}), ...(data.kind === 'message' ? { category: 'suslik.reply' } : {}) },
    ...data,
  } });
  if (data.kind === 'message') return alert('New reply');
  if (data.kind === 'test') return alert('Test notification: Apple push works');
  // Circles (§8.1): fixed, content-free words; the app opens Asks directly.
  if (data.kind === 'asks') return alert('Someone asked your Suslik');
  return { pushType: 'background', priority: 5, payload: { aps: { 'content-available': 1 }, ...data } };
}

/** Token is gone for good: the app was deleted, or the token belongs to another app or environment. */
function isDeadApnsToken (status, reason) {
  return status === 410 || (status === 400 && (reason === 'BadDeviceToken' || reason === 'DeviceTokenNotForTopic'));
}

/** One HTTP/2 connection to Apple, opened on first use and again after it closes. */
function http2Requester (origin) {
  let session = null;
  return ({ path: reqPath, headers, body }) => new Promise((resolve, reject) => {
    if (!session || session.closed || session.destroyed) {
      session = http2.connect(origin);
      session.on('error', () => { session = null; });
      session.on('goaway', () => { session = null; });
      session.unref();
    }
    const req = session.request({ ':method': 'POST', ':path': reqPath, ...headers });
    let status = 0, resHeaders = {}, text = '';
    req.setEncoding('utf8');
    req.setTimeout(15_000, () => req.close(http2.constants.NGHTTP2_CANCEL));
    req.on('response', (h) => { status = h[':status']; resHeaders = h; });
    req.on('data', (c) => { text += c; });
    req.on('end', () => resolve({ status, text, headers: resHeaders }));
    req.on('error', reject);
    req.on('close', () => { if (!status) reject(new Error('apns request closed without an answer')); });
    req.end(body);
  });
}

export class ApnsError extends Error {
  constructor (status, reason, message) {
    super(message);
    this.status = status;
    this.reason = reason;
  }
}

export class ApnsSender {
  /**
   * @param key     from loadApnsKey
   * @param request injectable for tests: ({ path, headers, body }) => { status, text, headers }
   */
  constructor ({ key, request = null, clock = () => Date.now(), sleep = (ms) => new Promise((r) => setTimeout(r, ms)), log = () => {} }) {
    this.key = key;
    this.origin = key.sandbox ? 'https://api.sandbox.push.apple.com' : 'https://api.push.apple.com';
    this.request = request || http2Requester(this.origin);
    this.clock = clock;
    this.sleep = sleep;
    this.log = log;
    this.cached = null; // { jwt, at }
  }

  /** The provider token: an ES256 JWT, reused for 50 minutes (Apple wants it between 20 and 60 minutes old). */
  providerToken (force = false) {
    const now = this.clock();
    if (!force && this.cached && now - this.cached.at < 50 * 60_000) return this.cached.jwt;
    const b64 = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');
    const unsigned = `${b64({ alg: 'ES256', kid: this.key.keyId })}.${b64({ iss: this.key.teamId, iat: Math.floor(now / 1000) })}`;
    const sig = crypto.sign('sha256', Buffer.from(unsigned), { key: this.key.pem, dsaEncoding: 'ieee-p1363' });
    this.cached = { jwt: `${unsigned}.${sig.toString('base64url')}`, at: now };
    return this.cached.jwt;
  }

  /** Resolves 'sent' or 'dead' (forget the token); throws after retries for anything else. */
  async send (token, data, { attempts = 3 } = {}) {
    const m = apnsMessage(data);
    const headers = {
      'apns-topic': this.key.topic, 'apns-push-type': m.pushType, 'apns-priority': String(m.priority),
      'apns-expiration': String(Math.floor(this.clock() / 1000) + 3600), 'content-type': 'application/json',
      ...(m.collapseId ? { 'apns-collapse-id': m.collapseId } : {}),
    };
    const body = JSON.stringify(m.payload);
    let refreshed = false;
    for (let attempt = 1; ; attempt++) {
      let status = 0, reason = '';
      try {
        const res = await this.request({ path: `/3/device/${token}`, headers: { ...headers, authorization: `bearer ${this.providerToken()}` }, body });
        status = Number(res.status) || 0;
        if (status === 200) return 'sent';
        try { reason = JSON.parse(res.text || '{}').reason || ''; } catch { /* no body */ }
      } catch (e) {
        reason = e.message;
      }
      if (isDeadApnsToken(status, reason)) return 'dead';
      if (status === 403 && reason === 'ExpiredProviderToken' && !refreshed) {
        refreshed = true;
        this.providerToken(true);
        continue;
      }
      const retriable = status === 0 || status === 429 || status >= 500;
      if (!retriable || attempt >= attempts) throw new ApnsError(status, reason, `apns send failed: ${status} ${reason}`.trim());
      await this.sleep(500 * 4 ** (attempt - 1));
    }
  }
}

/**
 * Device push tokens, and who to wake. A device is woken only while it has no live event
 * socket (an app in the foreground already gets everything over it).
 */
export class PushService {
  /** sender: Google (FCM) for Android; apns: Apple for iPhone. Either may be null (that platform gets no push). */
  constructor ({ db, sender = null, apns = null, isLive = () => false, log = () => {}, clock = () => Date.now() }) {
    this.db = db;
    this.senders = { fcm: sender, apns };
    this.isLive = isLive;
    this.log = log;
    this.clock = clock;
    this.sentMessages = new Set(); // "chatId:messageId", so a message wakes a device once
    db.exec(`CREATE TABLE IF NOT EXISTS push_tokens (
      device_id INTEGER PRIMARY KEY,
      provider TEXT NOT NULL,
      token TEXT NOT NULL,
      updated_at INTEGER NOT NULL
    )`);
  }

  /** The Google sender (kept for callers from before Apple push). */
  get sender () { return this.senders.fcm; }

  /** Some push is on; with a provider, that one is. */
  get enabled () { return !!(this.senders.fcm || this.senders.apns); }

  providerEnabled (provider) { return !!this.senders[provider]; }

  register (deviceId, token, provider = 'fcm') {
    token = String(token || '').trim();
    if (!token || token.length > 4096) throw new Error('bad token');
    // A token belongs to one installation: if another device row had it, that row is stale.
    this.db.prepare('DELETE FROM push_tokens WHERE token = ? AND device_id != ?').run(token, deviceId);
    this.db.prepare(`INSERT INTO push_tokens (device_id, provider, token, updated_at) VALUES (?, ?, ?, ?)
      ON CONFLICT(device_id) DO UPDATE SET provider = excluded.provider, token = excluded.token, updated_at = excluded.updated_at`)
      .run(deviceId, provider, token, Math.floor(this.clock() / 1000));
  }

  unregister (deviceId) {
    this.db.prepare('DELETE FROM push_tokens WHERE device_id = ?').run(deviceId);
  }

  tokenFor (deviceId) {
    return this.db.prepare('SELECT token FROM push_tokens WHERE device_id = ?').get(deviceId)?.token ?? null;
  }

  providerFor (deviceId) {
    return this.db.prepare('SELECT provider FROM push_tokens WHERE device_id = ?').get(deviceId)?.provider ?? null;
  }

  /** One push to one device through its own provider: 'sent' | 'dead' (token dropped) | null (no token or that push is off). Throws on errors. */
  async sendTo (deviceId, data) {
    const row = this.db.prepare('SELECT provider, token FROM push_tokens WHERE device_id = ?').get(deviceId);
    const sender = row && this.senders[row.provider];
    if (!sender) return null;
    const r = await sender.send(row.token, data);
    if (r === 'dead') this.unregister(deviceId);
    return r;
  }

  hasToken (deviceId) {
    return !!this.db.prepare('SELECT 1 FROM push_tokens WHERE device_id = ?').get(deviceId);
  }

  /** Signed-in devices of userId with a token, not counting excludeDeviceId. */
  targets (userId, excludeDeviceId = null) {
    return this.db.prepare(`SELECT p.device_id, p.token, p.provider FROM push_tokens p JOIN devices d ON d.id = p.device_id
      WHERE d.user_id = ? AND d.revoked_at IS NULL`).all(userId)
      .filter((t) => t.device_id !== excludeDeviceId && this.senders[t.provider]);
  }

  /** Wakes the user's offline devices. Never throws; resolves the number of pushes sent. */
  async wake (userId, data, { excludeDeviceId = null } = {}) {
    if (!this.enabled || userId == null) return 0;
    const payload = {};
    for (const [k, v] of Object.entries(data)) if (v != null) payload[k] = String(v);
    let sent = 0;
    await Promise.all(this.targets(userId, excludeDeviceId).map(async (t) => {
      if (this.isLive(t.device_id)) return;
      try {
        const r = await this.senders[t.provider].send(t.token, payload);
        if (r === 'dead') {
          this.unregister(t.device_id);
          this.log(`push: device ${t.device_id} token is gone, removed`);
        } else {
          sent++;
          this.log(`push: sent ${payload.kind} chat=${payload.chatId ?? '-'} to device ${t.device_id}`);
        }
      } catch (e) {
        this.log(`push: device ${t.device_id} (${t.provider}): ${e.message}`);
      }
    }));
    return sent;
  }

  /** A finished assistant message: wake once per message, and only for fresh ones (not history sync). */
  onMessage (message, userId) {
    if (!message || message.role !== 'assistant' || message.streaming) return null;
    if (!(message.date >= Math.floor(this.clock() / 1000) - 300)) return null;
    const key = `${message.chatId}:${message.id}`;
    if (this.sentMessages.has(key)) return null;
    this.sentMessages.add(key);
    if (this.sentMessages.size > 5000) this.sentMessages.delete(this.sentMessages.values().next().value);
    return this.wake(userId, { kind: 'message', chatId: message.chatId, messageId: message.id });
  }
}
