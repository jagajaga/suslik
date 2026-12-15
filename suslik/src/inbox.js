// SPDX-License-Identifier: AGPL-3.0-only

// The bot's own notifications to the owner (not tied to a chat): an inbox the app lists, pushed
// content-free like replies. Created by OpenClaw's suslik-notify skill on the bot-only listener.
// A notification may carry an interactive card (cards.js), shown under its first message in the chat it
// opens, and may ask for that chat to be made at once (`chat.open`) instead of on the first tap.

import crypto from 'node:crypto';
import { nowSec } from './db.js';

const KINDS = /^[a-z][a-z0-9_.-]{0,31}$/;
const TARGET = /^(suslik:\/\/(chats|chat\/\d+(\?message=\d+)?|meeting\/[^/?#\s]+|connector-proposal\/p[a-f0-9]{16}|person\/[^/?#\s]+|note\/[^?#\s]+|inbox(\/[^/?#\s]+)?|asks|settings(\/[a-z0-9-]{1,40})?)|https:\/\/\S+)$/;

export class InboxError extends Error {
  constructor (status, message) { super(message); this.status = status; }
}

export class Inbox {
  /** limits: per minute / per hour, across all of the bot's notifications. */
  /**
   * checkCard: validates a notification's card and returns it in its stored shape (cards.js normalizeCard; passed in,
   * not imported, because cards.js → bridge.js → inbox.js would be an import cycle). Without it a card is refused.
   * checkEmoji: one emoji or null (naming.js oneEmoji).
   */
  constructor ({ db, clock = () => Date.now(), limits = { minute: 6, hour: 40 }, asksLimits = { minute: 10, hour: 60 }, checkCard = null, checkEmoji = null }) {
    this.db = db;
    this.clock = clock;
    this.limits = limits;
    /** Circles' `asks` items (desk-core's digests, urgent asks, devices, checks, security) have a limit of their own,
     *  outside the shared count, so the bot's notifications can never crowd them out, nor they the bot's (§8.1). */
    this.asksLimits = asksLimits;
    this.checkCard = checkCard;
    this.checkEmoji = checkEmoji;
    db.exec(`CREATE TABLE IF NOT EXISTS inbox (
      id TEXT PRIMARY KEY,
      user_id INTEGER NOT NULL,
      title TEXT NOT NULL,
      body TEXT NOT NULL DEFAULT '',
      kind TEXT NOT NULL DEFAULT 'info',
      priority TEXT NOT NULL DEFAULT 'normal',
      target TEXT,
      actions TEXT NOT NULL DEFAULT '[]',
      dedupe_key TEXT,
      created_at INTEGER NOT NULL,
      expires_at INTEGER,
      read_at INTEGER,
      dismissed_at INTEGER,
      chat_id INTEGER
    );
    CREATE INDEX IF NOT EXISTS inbox_user ON inbox(user_id, created_at);
    CREATE INDEX IF NOT EXISTS inbox_dedupe ON inbox(user_id, dedupe_key);`);
    // The card shown under the notification in its chat (its stored shape, JSON), added 2026-11-18.
    const cols = db.prepare('PRAGMA table_info(inbox)').all().map((c) => c.name);
    if (!cols.includes('card')) db.exec('ALTER TABLE inbox ADD COLUMN card TEXT');
  }

  now () { return Math.floor(this.clock() / 1000); }

  /**
   * Validates and stores a notification. Returns { item, created }: an existing live item with the same
   * dedupeKey is returned as is (created false, nothing to push).
   */
  create (userId, input) {
    const b = input || {};
    const title = String(b.title ?? '').trim();
    if (!title) throw new InboxError(400, 'title is required');
    if (title.length > 200) throw new InboxError(400, 'title is too long (200 max)');
    const body = String(b.body ?? '');
    if (body.length > 20_000) throw new InboxError(413, 'body is too long');
    const kind = String(b.kind ?? 'info');
    if (!KINDS.test(kind)) throw new InboxError(400, 'bad kind');
    const priority = b.priority === 'high' ? 'high' : 'normal';
    const target = b.target == null || b.target === '' ? null : String(b.target);
    if (target && !TARGET.test(target)) throw new InboxError(400, 'target must be a suslik:// link or an https:// URL');
    const actions = Array.isArray(b.actions) ? b.actions : [];
    if (actions.length > 3) throw new InboxError(400, 'at most 3 actions');
    const cleanActions = actions.map((a) => {
      const id = String(a?.id ?? '').trim(), label = String(a?.label ?? '').trim();
      if (!/^[a-z0-9_.-]{1,40}$/i.test(id) || !label || label.length > 40) throw new InboxError(400, 'actions need an id and a label (40 chars max)');
      return { id, label };
    });
    let card = null;
    if (b.card != null) {
      if (!this.checkCard) throw new InboxError(501, 'cards are not enabled on this server');
      card = this.checkCard(b.card);
    }
    const chat = this.chatRequest(b.chat, target);
    const now = this.now();
    const expiresAt = b.expiresAt == null ? null : Math.floor(typeof b.expiresAt === 'number' ? b.expiresAt : Date.parse(b.expiresAt) / 1000);
    if (expiresAt != null && !(expiresAt > now)) throw new InboxError(400, 'expiresAt must be in the future');
    const dedupeKey = b.dedupeKey == null || b.dedupeKey === '' ? null : String(b.dedupeKey).slice(0, 200);
    if (dedupeKey) {
      const existing = this.db.prepare(`SELECT * FROM inbox WHERE user_id = ? AND dedupe_key = ? AND dismissed_at IS NULL
        AND (expires_at IS NULL OR expires_at > ?) AND created_at > ? ORDER BY created_at DESC LIMIT 1`).get(userId, dedupeKey, now, now - 86_400);
      if (existing) return { item: this.json(existing), created: false, chat: null };
    }
    const asks = kind === 'asks';
    const lim = asks ? this.asksLimits : this.limits;
    const count = (since) => this.db.prepare(`SELECT COUNT(*) AS n FROM inbox WHERE user_id = ? AND created_at > ? AND kind ${asks ? '=' : '!='} 'asks'`).get(userId, since).n;
    if (count(now - 60) >= lim.minute || count(now - 3600) >= lim.hour) throw new InboxError(429, 'too many notifications; try later or bundle them');
    const id = 'n' + crypto.randomBytes(9).toString('base64url');
    this.db.prepare(`INSERT INTO inbox (id, user_id, title, body, kind, priority, target, actions, dedupe_key, created_at, expires_at, card)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`).run(id, userId, title, body, kind, priority, target, JSON.stringify(cleanActions), dedupeKey, now, expiresAt,
      card ? JSON.stringify(card) : null);
    return { item: this.get(userId, id), created: true, chat };
  }

  /**
   * `chat: { open: true, title?, emoji? }`: make the notification's chat now (null = on the first tap, as before).
   * Checked before anything is stored, so a bad request leaves no notification behind.
   */
  chatRequest (c, target) {
    if (c == null) return null;
    if (typeof c !== 'object' || Array.isArray(c)) throw new InboxError(400, 'chat must be an object: { open: true, title?, emoji? }');
    if (c.open != null && typeof c.open !== 'boolean') throw new InboxError(400, 'chat.open must be true or false');
    if (c.open !== true) return null;
    if (target) throw new InboxError(400, 'a notification with a target opens that target; chat.open is for notifications without one');
    const title = c.title == null ? '' : String(c.title).replace(/\s+/g, ' ').trim();
    if (title.length > 80) throw new InboxError(400, 'chat.title is too long (80 max)');
    let emoji = null;
    if (c.emoji != null && c.emoji !== '') {
      emoji = this.checkEmoji ? this.checkEmoji(c.emoji) : null;
      if (!emoji || emoji !== String(c.emoji).trim()) throw new InboxError(400, 'chat.emoji must be a single emoji');
    }
    return { title, emoji };
  }

  json (r) {
    return {
      id: r.id, title: r.title, body: r.body, kind: r.kind, priority: r.priority, target: r.target,
      actions: JSON.parse(r.actions || '[]'), createdAt: r.created_at, expiresAt: r.expires_at,
      read: r.read_at != null, chatId: r.chat_id ?? null, hasCard: !!r.card,
    };
  }

  /** The card a notification carries, in its stored shape (null when none). */
  card (userId, id) {
    const r = this.db.prepare('SELECT card FROM inbox WHERE id = ? AND user_id = ?').get(String(id), userId);
    return r?.card ? JSON.parse(r.card) : null;
  }

  /** A test account's notifications go with it. */
  dropUser (userId) {
    this.db.prepare('DELETE FROM inbox WHERE user_id = ?').run(userId);
  }

  get (userId, id) {
    const r = this.db.prepare('SELECT * FROM inbox WHERE id = ? AND user_id = ?').get(String(id), userId);
    if (!r) throw new InboxError(404, 'not found');
    return this.json(r);
  }

  list (userId, { limit = 100 } = {}) {
    const n = Math.max(1, Math.min(Number(limit) || 100, 500));
    const rows = this.db.prepare(`SELECT * FROM inbox WHERE user_id = ? AND dismissed_at IS NULL AND (expires_at IS NULL OR expires_at > ?)
      ORDER BY created_at DESC LIMIT ?`).all(userId, this.now(), n);
    return { items: rows.map((r) => this.json(r)), unread: rows.filter((r) => r.read_at == null).length };
  }

  markRead (userId, id) {
    this.get(userId, id);
    this.db.prepare('UPDATE inbox SET read_at = COALESCE(read_at, ?) WHERE id = ? AND user_id = ?').run(this.now(), String(id), userId);
    return this.get(userId, id);
  }

  dismiss (userId, id) {
    this.get(userId, id);
    this.db.prepare('UPDATE inbox SET dismissed_at = ?, read_at = COALESCE(read_at, ?) WHERE id = ? AND user_id = ?').run(this.now(), this.now(), String(id), userId);
    return {};
  }

  setChat (userId, id, chatId) {
    this.db.prepare('UPDATE inbox SET chat_id = ? WHERE id = ? AND user_id = ?').run(chatId, String(id), userId);
  }
}

/** The bot's notification as the first message of the chat it opens (also the context the bot gets). */
export function seedText (item) {
  return item.body ? `**${item.title}**\n\n${item.body}` : `**${item.title}**`;
}

/**
 * The card under that message, as the bot reads it with the notification when he first answers or writes: its id
 * (the answer quotes it), what it asked and the ids of its choices, so "[Suslik card answer] …" and a plain reply
 * ("archive the first three") both make sense. Cut at `max` characters.
 */
export function cardContext (id, card, max = 4000) {
  const head = `[Under it you attached the card ${id}: ${card.kind} «${card.title}»${card.text ? ` — ${card.text}` : ''}]`;
  const rows = (card.items || card.options || card.fields || []).map((x) => `- ${x.id}: ${x.label}${x.detail ? ` — ${x.detail}` : ''}${x.checked ? ' (suggested)' : ''}`);
  let out = head;
  for (const r of rows) {
    if (out.length + r.length + 1 > max) { out += `\n- … ${rows.length} in all`; break; }
    out += `\n${r}`;
  }
  return out;
}
