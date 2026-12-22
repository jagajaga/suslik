// SPDX-License-Identifier: AGPL-3.0-only

// Claude Messages calls (chat naming, folders, dossiers) through the owner's Claude subscription first, the API key
// only as a fallback. The subscription token is the one the bot (OpenClaw) uses: its auth profile
// anthropic:manual in OpenClaw's state database (mounted read-only), re-read whenever that database changes.
// A subscription token is accepted only with the OAuth beta header and a system prompt that starts with the Claude
// Code identity block; the real instructions follow it as a second block.
//
// The API key is the owner's own (owner: "only for me"): only a call made for the owner's account
// (OWNER_ID) may fall back to it. Any other account (test users, setup and pairing accounts) — or a call that does
// not say whose it is — gets the subscription or a clear error, never the key.
import fs from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { postJson, postAnthropicStream, AiError } from './ai.js';
import { selectedMessages } from './selected-ai.js';
import { OWNER_ID } from './auth.js';

export const MESSAGES_URL = 'https://api.anthropic.com/v1/messages';
export const CLAUDE_CODE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude.";
export const OAUTH_BETA = 'oauth-2025-04-20';
const PROFILE = 'anthropic:manual';

/** Path -> { sig, token }: the token is read again only when the database or its WAL changed. */
const cache = new Map();

/** SQLite's file change counter (header bytes 24-27, raised by every write outside WAL mode), or ''. */
function changeCounter (file) {
  let fd;
  try {
    fd = fs.openSync(file, 'r');
    const b = Buffer.alloc(4);
    return fs.readSync(fd, b, 0, 4, 24) === 4 ? String(b.readUInt32BE(0)) : '';
  } catch { return ''; } finally { if (fd !== undefined) fs.closeSync(fd); }
}

// The time and size alone miss a rewrite of the same size within one tick of the file system's clock
// (milliseconds apart on a fast disk); the change counter does not.
function signature (file) {
  const part = (f, more = () => '') => { try { const s = fs.statSync(f); return `${s.mtimeMs}:${s.size}${more()}`; } catch { return '-'; } };
  return `${part(file, () => `:${changeCounter(file)}`)}|${part(`${file}-wal`)}`;
}

function expired (expires, now) {
  if (expires == null || expires === '' || expires === 0) return false;
  const at = typeof expires === 'number' ? expires : Date.parse(expires);
  return Number.isFinite(at) && at <= now;
}

/** The subscription token from OpenClaw's state database, or '' (no file, no profile, expired, unreadable). */
export function subscriptionToken (file, { now = Date.now(), log = () => {} } = {}) {
  if (!file) return '';
  const sig = signature(file);
  if (sig.startsWith('-|')) { cache.delete(file); return ''; }
  const hit = cache.get(file);
  let token;
  if (hit && hit.sig === sig) token = hit.token;
  else {
    token = { value: '', expires: null };
    let db;
    try {
      db = new DatabaseSync(file, { readOnly: true });
      const row = db.prepare('SELECT value_json FROM config_machine_state WHERE state_key = ?').get('authProfiles.store');
      const p = row ? JSON.parse(row.value_json)?.profiles?.[PROFILE] : null;
      if (p && typeof p.token === 'string' && p.token) token = { value: p.token, expires: p.expires ?? null };
    } catch (e) {
      log(`claude: subscription token unreadable: ${e.message}`);
    } finally {
      try { db?.close(); } catch { /* closed */ }
    }
    cache.set(file, { sig, token });
  }
  return token.value && !expired(token.expires, now) ? token.value : '';
}

/** Whether the API key may answer a call made for `userId`: the owner's account only. */
export function keyAllowed (ai = {}, userId) {
  return !!ai.anthropicKey && userId != null && Number(userId) === OWNER_ID;
}

/** Why no Claude call can be made for `userId`: the key exists but is the owner's, or there is nothing at all. */
export function noClaudeError (ai = {}, userId) {
  return new AiError(ai.anthropicKey && !keyAllowed(ai, userId)
    ? `no Claude subscription, and the API key is only for the owner's account (not user ${userId ?? 'unknown'})`
    : 'no model configured');
}

/** Whether a Claude call can be made for `userId` at all (a subscription token, or the API key for the owner). */
export function hasClaude (ai = {}, userId) {
  if (ai.selectedDir) return userId != null && Number(userId) === OWNER_ID;
  return !!(keyAllowed(ai, userId) || subscriptionToken(ai.claudeTokenDb));
}

/** The system prompt as blocks, the Claude Code identity first (required for a subscription token). */
export function withIdentity (system) {
  const identity = { type: 'text', text: CLAUDE_CODE_IDENTITY };
  if (system == null || system === '') return [identity];
  if (Array.isArray(system)) return [identity, ...system];
  return [identity, { type: 'text', text: String(system) }];
}

/** anthropic-beta values merged (comma-separated, each once). */
export function mergeBeta (...values) {
  const all = values.flatMap((v) => String(v ?? '').split(',')).map((s) => s.trim()).filter(Boolean);
  return [...new Set(all)].join(',');
}

function lowerKeys (headers) {
  return Object.fromEntries(Object.entries(headers || {}).map(([k, v]) => [k.toLowerCase(), v]));
}

/** Headers and body for one credential. */
export function claudeRequest (cred, body, headers = {}) {
  const h = { 'anthropic-version': '2023-06-01', ...lowerKeys(headers) };
  if (cred.via === 'subscription') {
    h.authorization = `Bearer ${cred.secret}`;
    h['anthropic-beta'] = mergeBeta(h['anthropic-beta'], OAUTH_BETA);
    return { headers: h, body: { ...body, system: withIdentity(body.system) } };
  }
  h['x-api-key'] = cred.secret;
  return { headers: h, body };
}

/**
 * POST a Messages request: the subscription token first, the API key when there is no token or the token is
 * refused (401) or rate-limited (429) — and only when the call is made for the owner (`userId` = OWNER_ID).
 * Resolves to the response (streamed responses read to the end) plus `via`: 'subscription' or 'api-key', for the
 * caller's log line.
 */
export async function claudeMessages (fetchImpl, ai = {}, body, { timeoutMs = 60_000, stream = false, headers = {}, log = () => {}, label = 'claude', userId } = {}) {
  if (ai.selectedDir) {
    if (userId == null || Number(userId) !== OWNER_ID) throw new AiError('The selected account is owner-only');
    return selectedMessages(ai.selectedDir, body);
  }
  const creds = [];
  const token = subscriptionToken(ai.claudeTokenDb, { log });
  if (token) creds.push({ via: 'subscription', secret: token });
  const ownerOnly = !!ai.anthropicKey && !keyAllowed(ai, userId);
  if (keyAllowed(ai, userId)) creds.push({ via: 'api-key', secret: ai.anthropicKey });
  if (!creds.length) throw noClaudeError(ai, userId);
  for (let i = 0; i < creds.length; i++) {
    const cred = creds[i];
    const req = claudeRequest(cred, body, headers);
    try {
      const r = stream
        ? await postAnthropicStream(fetchImpl, MESSAGES_URL, req.headers, req.body, timeoutMs)
        : await postJson(fetchImpl, MESSAGES_URL, req.headers, req.body, timeoutMs);
      return { ...r, via: cred.via };
    } catch (e) {
      const next = creds[i + 1];
      if (cred.via === 'subscription' && next && (e.status === 401 || e.status === 429)) {
        log(`${label}: subscription refused (HTTP ${e.status}), falling back to the API key`);
        continue;
      }
      if (cred.via === 'subscription' && ownerOnly && (e.status === 401 || e.status === 429)) {
        log(`${label}: subscription refused (HTTP ${e.status}); no API key fallback for user ${userId ?? 'unknown'}`);
        throw new AiError('Your Claude subscription refused this, and the API key is only for the owner\'s account', { status: e.status });
      }
      throw e;
    }
  }
  throw new AiError('no model configured');
}
