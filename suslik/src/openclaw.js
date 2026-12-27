// SPDX-License-Identifier: AGPL-3.0-only

// Operator client for the OpenClaw Gateway WebSocket protocol (v4).
//
// Connects through the gateway's trusted-proxy path (Remote-User + X-Forwarded-For from a
// trusted proxy network) with a persistent Ed25519 device identity. The first connect
// creates a pairing request that the owner approves once with `openclaw devices approve`;
// afterwards the issued device token is stored next to the identity.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { EventEmitter } from 'node:events';
import WebSocket from 'ws';

// operator.admin as well: without it Suslik's chats never get Full Access, so every OpenClaw
// change asked from Suslik (adding an MCP server, say) waited on an approval OpenClaw then
// refused, since it does not count suslik-gateway as the owner. The owner's own chats must
// be able to change his own Gateway. Adding a scope re-pairs once: approve it with
// `openclaw devices approve <id>` (the id is in the gateway's status).
const SCOPES = ['operator.read', 'operator.write', 'operator.admin'];
const CLIENT = { id: 'cli', version: '0.1.0', platform: 'linux', mode: 'cli', deviceFamily: 'server', displayName: 'suslik-gateway' };

export class OpenClawError extends Error {
  constructor (error) {
    super(error?.message || 'OpenClaw error');
    this.code = error?.code;
    this.details = error?.details;
    this.retryAfterMs = error?.retryAfterMs;
    this.retryable = error?.retryable === true;
  }
}

export function loadIdentity (file) {
  if (fs.existsSync(file)) {
    const j = JSON.parse(fs.readFileSync(file, 'utf8'));
    return j;
  }
  const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
  const raw = publicKey.export({ format: 'der', type: 'spki' }).subarray(-32);
  const identity = {
    pub: raw.toString('base64url'),
    priv: privateKey.export({ format: 'pem', type: 'pkcs8' }),
    deviceId: crypto.createHash('sha256').update(raw).digest('hex'),
  };
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify(identity), { mode: 0o600 });
  return identity;
}

/** The v3 device-auth payload the gateway verifies (gateway-client buildDeviceAuthPayloadV3). */
export function deviceAuthPayload ({ deviceId, clientId, clientMode, role, scopes, signedAt, token, nonce, platform, deviceFamily }) {
  return ['v3', deviceId, clientId, clientMode, role, scopes.join(','), String(signedAt), token || '', nonce,
    String(platform || '').toLowerCase(), String(deviceFamily || '').toLowerCase()].join('|');
}

export class OpenClawClient extends EventEmitter {
  constructor ({ url, proxyUser, proxyClientIp, password, identityFile, log = () => {} }) {
    super();
    this.url = url;
    this.proxyUser = proxyUser;
    this.proxyClientIp = proxyClientIp;
    this.password = password;
    this.identityFile = identityFile;
    this.tokenFile = identityFile.replace(/\.json$/, '') + '.token';
    this.log = log;
    this.ws = null;
    this.ready = false;
    this.closed = false;
    this.pending = new Map();
    this.nextId = 1;
    this.backoffMs = 1000;
    this.lastSeq = null;
    this.status = 'connecting';
    this.hello = null;
  }

  start () {
    this.identity = loadIdentity(this.identityFile);
    this.connect();
  }

  stop () {
    this.closed = true;
    clearTimeout(this.reconnectTimer);
    this.ws?.close();
  }

  /**
   * GET on OpenClaw's HTTP side (same origin as the socket) with the trusted-proxy headers the socket uses,
   * for its authenticated media routes (a reply's managed files). Only OpenClaw-relative paths.
   */
  async httpGet (pathname, { timeoutMs = 120_000 } = {}) {
    if (!/^\/api\//.test(String(pathname)) || /(^|\/)\.\.(\/|$)/.test(pathname)) throw new Error('not an OpenClaw API path');
    const origin = new URL(this.url);
    origin.protocol = origin.protocol === 'wss:' ? 'https:' : 'http:';
    const headers = {};
    if (this.proxyUser) {
      headers['Remote-User'] = this.proxyUser;
      headers['X-Forwarded-For'] = this.proxyClientIp;
      headers['X-Forwarded-Proto'] = 'https';
    }
    return fetch(new URL(pathname, origin), { headers, redirect: 'error', signal: AbortSignal.timeout(timeoutMs) });
  }

  token () {
    try { return fs.readFileSync(this.tokenFile, 'utf8').trim(); } catch { return ''; }
  }

  connect () {
    if (this.closed) return;
    this.status = 'connecting';
    this.lastSeq = null; // events of a new connection start a new sequence
    const headers = {};
    if (this.proxyUser) {
      headers['Remote-User'] = this.proxyUser;
      headers['X-Forwarded-For'] = this.proxyClientIp;
      headers['X-Forwarded-Proto'] = 'https';
    }
    const ws = new WebSocket(this.url, { headers, maxPayload: 64 * 1024 * 1024 });
    this.ws = ws;
    ws.on('message', (buf) => this.onFrame(ws, buf));
    ws.on('close', () => this.onDrop(ws));
    ws.on('error', (e) => this.log(`openclaw socket error: ${e.message}`));
  }

  onDrop (ws) {
    this.log(`openclaw socket closed`);
    if (ws !== this.ws) return;
    const wasReady = this.ready;
    this.ready = false;
    this.ws = null;
    for (const [, p] of this.pending) p.reject(new OpenClawError({ code: 'DISCONNECTED', message: 'OpenClaw connection lost' }));
    this.pending.clear();
    if (wasReady) this.emit('down');
    if (this.closed) return;
    const delay = this.backoffMs + Math.floor(Math.random() * 500);
    this.backoffMs = Math.min(this.backoffMs * 2, 30_000);
    this.reconnectTimer = setTimeout(() => this.connect(), delay);
  }

  send (ws, frame) {
    ws.send(JSON.stringify(frame));
  }

  rawRequest (ws, method, params, timeoutMs = 60_000) {
    const id = String(this.nextId++);
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new OpenClawError({ code: 'TIMEOUT', message: `${method} timed out` }));
      }, timeoutMs);
      this.pending.set(id, {
        resolve: (v) => { clearTimeout(timer); resolve(v); },
        reject: (e) => { clearTimeout(timer); reject(e); },
      });
      this.send(ws, { type: 'req', id, method, params });
    });
  }

  /** RPC on the established connection. Rejects with OpenClawError. */
  async request (method, params = {}, { timeoutMs = 60_000 } = {}) {
    if (!this.ready || !this.ws) {
      throw new OpenClawError({ code: 'UNAVAILABLE', message: 'OpenClaw is not connected' });
    }
    return this.rawRequest(this.ws, method, params, timeoutMs);
  }

  async onFrame (ws, buf) {
    let f;
    try { f = JSON.parse(buf); } catch { return; }
    if (f.type === 'res') {
      const p = this.pending.get(f.id);
      if (!p) return;
      this.pending.delete(f.id);
      if (f.ok) p.resolve(f.payload); else p.reject(new OpenClawError(f.error));
      return;
    }
    if (f.type !== 'event') return;
    if (f.event === 'connect.challenge') {
      await this.handshake(ws, f.payload);
      return;
    }
    if (typeof f.seq === 'number') {
      if (this.lastSeq !== null && f.seq > this.lastSeq + 1) {
        // Lost part of the live baseline: reconnect and resync (transport.md).
        this.log(`openclaw event gap ${this.lastSeq} -> ${f.seq}, reconnecting`);
        this.lastSeq = null;
        this.emit('event', f.event, f.payload);
        ws.close();
        return;
      }
      this.lastSeq = f.seq;
    }
    this.emit('event', f.event, f.payload);
  }

  async handshake (ws, { nonce, ts }) {
    const id = this.identity;
    const token = this.token();
    const payload = deviceAuthPayload({
      deviceId: id.deviceId, clientId: CLIENT.id, clientMode: CLIENT.mode, role: 'operator', scopes: SCOPES,
      signedAt: ts, token, nonce, platform: CLIENT.platform, deviceFamily: CLIENT.deviceFamily,
    });
    const signature = crypto.sign(null, Buffer.from(payload), id.priv).toString('base64url');
    const auth = {};
    if (token) auth.token = token;
    if (this.password) auth.password = this.password;
    try {
      this.ready = false;
      const hello = await this.rawRequest(ws, 'connect', {
        minProtocol: 4, maxProtocol: 4,
        client: { id: CLIENT.id, version: CLIENT.version, platform: CLIENT.platform, mode: CLIENT.mode, deviceFamily: CLIENT.deviceFamily, displayName: CLIENT.displayName },
        // Without this capability OpenClaw silently omits live tool events for our runs.
        // `approvals`: only a client that says it shows them is sent openclaw/exec/plugin.approval.* (approvals.js).
        role: 'operator', scopes: SCOPES, caps: ['tool-events', 'approvals'], auth,
        device: { id: id.deviceId, publicKey: id.pub, signature, signedAt: ts, nonce },
      }, 20_000);
      const newToken = hello?.auth?.deviceToken;
      if (newToken && newToken !== token) {
        fs.writeFileSync(this.tokenFile, newToken, { mode: 0o600 });
      }
      this.hello = hello;
      this.ready = true;
      this.status = 'ready';
      this.backoffMs = 1000;
      this.log(`openclaw connected, scopes ${(hello?.auth?.scopes || []).join(',')}`);
      this.emit('ready', hello);
    } catch (e) {
      if (e.details?.code === 'PAIRING_REQUIRED') {
        this.status = `pairing required: run "openclaw devices approve ${e.details.requestId}" on the gateway host`;
      } else {
        this.status = `connect failed: ${e.code || ''} ${e.message}`;
      }
      this.log(`openclaw ${this.status}`);
      ws.close();
    }
  }
}
