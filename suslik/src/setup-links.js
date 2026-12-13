// SPDX-License-Identifier: AGPL-3.0-only

// One-time links the setup page opens in a new tab to connect a service through this server, once it is up (the page's
// "Connect your services" step, setup/src/services.js). The setup driver asks for one (suslik-admin setup-link) and
// publishes it in the setup status (result.connect_links), which only the holder of the setup code reads; the setup
// code itself is never in a URL. A link is good for an hour and for one sign-in that starts; only its SHA-256 is kept.
import crypto from 'node:crypto';
import { tokenHash } from './auth.js';

export const SETUP_LINK_TTL_S = 3600;
export const SETUP_LINK_TOKEN = /^[A-Za-z0-9_-]{43}$/;
const KINDS = new Set(['google']);

export class SetupLinks {
  constructor ({ db, clock = () => Date.now() }) {
    this.db = db;
    this.clock = clock;
    db.exec(`CREATE TABLE IF NOT EXISTS setup_links (
      token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, used_at INTEGER
    );`);
  }

  now () { return Math.floor(this.clock() / 1000); }

  /** A new link's token for `kind` (google): { token, expires } (unix seconds). */
  mint (kind = 'google') {
    if (!KINDS.has(kind)) throw new Error(`no setup link for ${kind}`);
    const now = this.now();
    this.db.prepare('DELETE FROM setup_links WHERE expires_at < ?').run(now - 24 * 3600);
    const token = crypto.randomBytes(32).toString('base64url');
    const expires = now + SETUP_LINK_TTL_S;
    this.db.prepare('INSERT INTO setup_links (token_hash, kind, created_at, expires_at) VALUES (?, ?, ?, ?)').run(tokenHash(token), kind, now, expires);
    return { token, expires };
  }

  /** Whether `token` is a live, unused link for `kind`; nothing changes (use() spends it). */
  valid (token, kind) {
    if (typeof token !== 'string' || !SETUP_LINK_TOKEN.test(token)) return false;
    const row = this.db.prepare('SELECT * FROM setup_links WHERE token_hash = ?').get(tokenHash(token));
    return !!row && row.kind === kind && row.used_at == null && row.expires_at > this.now();
  }

  /** Spends a valid link: true once, false ever after (and for a link that is not one). */
  use (token, kind) {
    if (!this.valid(token, kind)) return false;
    const r = this.db.prepare('UPDATE setup_links SET used_at = ? WHERE token_hash = ? AND used_at IS NULL').run(this.now(), tokenHash(token));
    return r.changes === 1;
  }
}
