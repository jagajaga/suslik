// SPDX-License-Identifier: AGPL-3.0-only
/**
 * Settings → Secrets & payments in the app: the owner's secrets, logins, payment card, limits and
 * the assistant's waiting requests (the bot's selfadmin/appops.py, docs/modules/app-secure.md).
 *
 * This server only carries them. GET serves the redacted view the host writes; a change is left as
 * a file for the host, which applies it only when it is signed by a phone key the owner enrolled
 * with his authenticator code (the key lives in the phone's keystore behind its fingerprint). So a
 * change made up here, or by anyone who reaches this server, is refused by the host. Owner only.
 * Bodies (a card, a secret) are never logged; the request file is removed by the host on reading.
 */
import fs from 'node:fs';
import path from 'node:path';

export class SecureError extends Error {
  constructor (status, message) { super(message); this.status = status; }
}

const ID = /^[a-f0-9]{16,32}$/;
export const OPS = new Set(['device.enroll', 'secret.set', 'secret.clear', 'google.unlink', 'grant.revoke', 'card.save',
  'card.delete', 'pay.limits', 'pay.on', 'pay.off', 'approval.approve', 'approval.deny', 'device.forget']);
const MAX_PAYLOAD = 24_000;

export class SecureOps {
  constructor ({ dir, waitMs = 20_000, pollMs = 200, sleep = (ms) => new Promise((r) => setTimeout(r, ms)) }) {
    this.dir = dir;
    this.waitMs = waitMs;
    this.pollMs = pollMs;
    this.sleep = sleep;
  }

  _read (name) {
    try {
      return JSON.parse(fs.readFileSync(path.join(this.dir, name), 'utf8'));
    } catch {
      return null;
    }
  }

  /** What the host last published; available:false when it has not (yet) on this server. */
  view () {
    const v = this._read('view.json');
    return v ? { available: true, ...v } : { available: false };
  }

  /** Checks the shape only (the host checks the rest) and leaves the request for the host. */
  async submit (deviceId, body) {
    const b = body || {};
    if (typeof b.payload !== 'string' || !b.payload.length || b.payload.length > MAX_PAYLOAD) throw new SecureError(400, 'bad request');
    let p;
    try { p = JSON.parse(b.payload); } catch { throw new SecureError(400, 'bad request'); }
    if (!p || typeof p !== 'object' || !ID.test(String(p.id)) || !OPS.has(p.op)) throw new SecureError(400, 'bad request');
    if (typeof b.key !== 'string' || !/^[A-Za-z0-9+/=]{40,400}$/.test(b.key)) throw new SecureError(400, 'bad request');
    if (b.sig != null && (typeof b.sig !== 'string' || !/^[A-Za-z0-9+/=]{8,200}$/.test(b.sig))) throw new SecureError(400, 'bad request');
    const inbox = path.join(this.dir, 'requests');
    if (!fs.existsSync(inbox)) throw new SecureError(503, 'Secrets & payments are not set up on this server');
    const file = path.join(inbox, `${p.id}.json`);
    const result = path.join(this.dir, 'results', `${p.id}.json`);
    if (fs.existsSync(file) || fs.existsSync(result)) throw new SecureError(409, 'this request was sent already');
    const tmp = path.join(inbox, `.${p.id}.tmp`);
    const req = { payload: b.payload, key: b.key, device: deviceId };
    if (b.sig) req.sig = b.sig;
    fs.writeFileSync(tmp, JSON.stringify(req), { mode: 0o600, flag: 'wx' });
    fs.renameSync(tmp, file);         // whole or not at all: the host's unit fires on the name
    for (let waited = 0; waited < this.waitMs; waited += this.pollMs) {
      const r = this.take(p.id);
      if (r.state === 'done') return r;
      await this.sleep(this.pollMs);
    }
    return { id: p.id, state: 'pending' };
  }

  /** The host's answer to one request, once. */
  take (id) {
    if (!ID.test(String(id))) throw new SecureError(400, 'bad request');
    const r = this._read(path.join('results', `${id}.json`));
    if (!r) return { id, state: 'pending' };
    fs.rmSync(path.join(this.dir, 'results', `${id}.json`), { force: true });
    return { id, state: 'done', ok: r.ok === true, message: String(r.message || ''), device: r.device };
  }
}

export function registerSecure (api, secure) {
  const owner = (req) => {
    if (!secure) throw new SecureError(501, 'Secrets & payments are not enabled on this server');
    if (req.device.user_id !== 1) throw new SecureError(403, 'Only the owner can see this');
    return secure;
  };
  api.get('/api/v1/secure', async (req) => owner(req).view());
  api.post('/api/v1/secure/ops', async (req) => owner(req).submit(req.device.id, req.body));
  api.get('/api/v1/secure/ops/:id', async (req) => owner(req).take(req.params.id));
}
