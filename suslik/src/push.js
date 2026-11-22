// SPDX-License-Identifier: AGPL-3.0-only

// Google push (FCM HTTP v1) for devices whose app is not connected.
//
// Privacy: a push carries no message content, only what happened and where
// ({ kind, chatId, messageId }); the app fetches the message itself over HTTPS.

import crypto from 'node:crypto';
import fs from 'node:fs';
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

/**
 * Device push tokens, and who to wake. A device is woken only while it has no live event
 * socket (an app in the foreground already gets everything over it).
 */
export class PushService {
  constructor ({ db, sender = null, isLive = () => false, log = () => {}, clock = () => Date.now() }) {
    this.db = db;
    this.sender = sender;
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

  get enabled () { return !!this.sender; }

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

  hasToken (deviceId) {
    return !!this.db.prepare('SELECT 1 FROM push_tokens WHERE device_id = ?').get(deviceId);
  }

  /** Signed-in devices of userId with a token, not counting excludeDeviceId. */
  targets (userId, excludeDeviceId = null) {
    return this.db.prepare(`SELECT p.device_id, p.token FROM push_tokens p JOIN devices d ON d.id = p.device_id
      WHERE d.user_id = ? AND d.revoked_at IS NULL AND p.provider = 'fcm'`).all(userId)
      .filter((t) => t.device_id !== excludeDeviceId);
  }

  /** Wakes the user's offline devices. Never throws; resolves the number of pushes sent. */
  async wake (userId, data, { excludeDeviceId = null } = {}) {
    if (!this.sender || userId == null) return 0;
    const payload = {};
    for (const [k, v] of Object.entries(data)) if (v != null) payload[k] = String(v);
    let sent = 0;
    await Promise.all(this.targets(userId, excludeDeviceId).map(async (t) => {
      if (this.isLive(t.device_id)) return;
      try {
        const r = await this.sender.send(t.token, payload);
        if (r === 'dead') {
          this.unregister(t.device_id);
          this.log(`push: device ${t.device_id} token is gone, removed`);
        } else {
          sent++;
          this.log(`push: sent ${payload.kind} chat=${payload.chatId ?? '-'} to device ${t.device_id}`);
        }
      } catch (e) {
        this.log(`push: device ${t.device_id}: ${e.message}`);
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
