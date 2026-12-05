// SPDX-License-Identifier: AGPL-3.0-only

// SQLite storage (node:sqlite). One file, owned by this service.
import { DatabaseSync } from 'node:sqlite';
import fs from 'node:fs';
import path from 'node:path';
import { CHAT_LOOK_COLUMNS, avatarJson, displayTitle } from './chat-look.js';
import { mentionsJson } from './mentions.js';

const SCHEMA = `
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- id 1 is the owner. Other rows are short-lived test accounts (suslik-admin test-user):
-- they only ever see their own chats, never the owner's or the Telegram ones.
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'test',      -- owner | test
  password_hash TEXT,
  totp_secret_enc TEXT,
  totp_last_step INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO users (id, name, role) VALUES (1, 'owner', 'owner');

-- Legacy global lockout (before per-address/per-name throttling); kept so old databases open unchanged. Unused.
CREATE TABLE IF NOT EXISTS auth_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  failures INTEGER NOT NULL DEFAULT 0,
  locked_until INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO auth_state (id) VALUES (1);

-- Sign-in failures (auth.js): scope 'ip:<address>', 'user:<name>' or 'global'. Failures count within a window of
-- the lockout length; reaching the scope's limit locks that scope (only) until locked_until (ms).
-- This server's own id, made once with the database (a restore from backup keeps it). Apps use it with the
-- user id to tell whose recordings and unsent work they hold: an address is not an identity (LAN, public, tailnet).
CREATE TABLE IF NOT EXISTS server_identity (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  value TEXT NOT NULL
);
INSERT OR IGNORE INTO server_identity (id, value) VALUES (1, lower(hex(randomblob(16))));

CREATE TABLE IF NOT EXISTS login_failures (
  scope TEXT PRIMARY KEY,
  failures INTEGER NOT NULL DEFAULT 0,
  window_start INTEGER NOT NULL DEFAULT 0,
  locked_until INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS devices (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL DEFAULT 1 REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  created_at INTEGER NOT NULL,
  last_seen_at INTEGER NOT NULL,
  revoked_at INTEGER
);

CREATE TABLE IF NOT EXISTS passkeys (
  id TEXT PRIMARY KEY,           -- credential id, base64url
  user_id INTEGER NOT NULL DEFAULT 1 REFERENCES users(id) ON DELETE CASCADE,
  public_key BLOB NOT NULL,
  counter INTEGER NOT NULL,
  transports TEXT NOT NULL DEFAULT '[]',
  name TEXT NOT NULL,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS chats (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_key TEXT NOT NULL UNIQUE,
  user_id INTEGER NOT NULL DEFAULT 1,
  session_id TEXT,
  title TEXT NOT NULL DEFAULT '',
  origin TEXT NOT NULL DEFAULT 'app',     -- app | telegram
  archived INTEGER NOT NULL DEFAULT 0,
  pinned INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  last_read_id INTEGER NOT NULL DEFAULT 0,
  synced INTEGER NOT NULL DEFAULT 0,
  deleted INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
  chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  id INTEGER NOT NULL,
  role TEXT NOT NULL,                     -- user | assistant
  text TEXT NOT NULL DEFAULT '',
  date INTEGER NOT NULL,                  -- unix seconds
  streaming INTEGER NOT NULL DEFAULT 0,
  client_id TEXT,
  run_id TEXT,
  oc_id TEXT,                             -- OpenClaw transcript row id (__openclaw.id)
  attachments TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY (chat_id, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS messages_oc ON messages(chat_id, oc_id) WHERE oc_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS messages_client ON messages(chat_id, client_id) WHERE client_id IS NOT NULL;

-- Owner messages stored but not yet taken by OpenClaw (it was down or restarting), delivered in order per chat
-- when it is back (bridge.js, outbox). A row goes when OpenClaw accepts the message; 'failed' rows stay so a
-- Resend keeps the same idempotency key. Times in ms.
-- "Ask Suslik" on meetings: which chat a request made (POST /api/v1/discussions is idempotent).
CREATE TABLE IF NOT EXISTS discussion_requests (
  user_id INTEGER NOT NULL,
  req_key TEXT NOT NULL,
  chat_id INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (user_id, req_key)
);

-- Idempotency-Key of the apps' writes (idempotency.js): the first answer to (user, key), replayed to its retries for
-- 24 hours (swept hourly). state running: the first request is still being answered. Times in ms.
CREATE TABLE IF NOT EXISTS idempotency_keys (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  key TEXT NOT NULL,
  method TEXT NOT NULL,
  path TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'running',  -- running | done
  status INTEGER NOT NULL DEFAULT 0,
  headers TEXT NOT NULL DEFAULT '{}',     -- JSON: the answer's headers but framing and encoding
  body BLOB,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (user_id, key)
);
CREATE INDEX IF NOT EXISTS idempotency_keys_created ON idempotency_keys(created_at);

CREATE TABLE IF NOT EXISTS outbox (
  chat_id INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  idem_key TEXT NOT NULL,                 -- OpenClaw idempotencyKey: the app's client id, else made once here
  state TEXT NOT NULL DEFAULT 'waiting',  -- waiting | failed
  created_at INTEGER NOT NULL,            -- the give-up clock starts here (reset by a Resend)
  attempts INTEGER NOT NULL DEFAULT 0,
  next_at INTEGER NOT NULL DEFAULT 0,     -- earliest next attempt while connected (backoff)
  last_error TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (chat_id, message_id)
);

-- Background work (background.js): sub-agent sessions the bot started for a chat, one row each, nested ones
-- too. data is the app's snapshot (JSON, see docs/API.md); never a transcript. Times in ms.
CREATE TABLE IF NOT EXISTS background_work (
  id TEXT PRIMARY KEY,
  session_key TEXT NOT NULL UNIQUE,
  chat_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  parent_key TEXT NOT NULL DEFAULT '',     -- '' when the chat's own turn started it
  status TEXT NOT NULL,                    -- running | done | failed | cancelled
  started_at INTEGER NOT NULL,
  ended_at INTEGER,
  data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS background_work_chat ON background_work (chat_id, started_at);
`;

export function openDb (dbPath) {
  if (dbPath !== ':memory:') {
    fs.mkdirSync(path.dirname(dbPath), { recursive: true });
  }
  const db = new DatabaseSync(dbPath);
  db.exec(SCHEMA);
  // Columns added after the first release.
  const cols = (t) => db.prepare(`PRAGMA table_info(${t})`).all().map((c) => c.name);
  if (!cols('devices').includes('account')) db.exec("ALTER TABLE devices ADD COLUMN account TEXT NOT NULL DEFAULT ''");
  if (!cols('devices').includes('method')) db.exec("ALTER TABLE devices ADD COLUMN method TEXT NOT NULL DEFAULT ''");
  // What the app last reported about itself (version, push state); see /api/v1/devices/diagnostics.
  if (!cols('devices').includes('diagnostics')) db.exec("ALTER TABLE devices ADD COLUMN diagnostics TEXT NOT NULL DEFAULT ''");
  if (!cols('devices').includes('diagnostics_at')) db.exec('ALTER TABLE devices ADD COLUMN diagnostics_at INTEGER NOT NULL DEFAULT 0');
  // A chat opened from a bot notification: its text, given to OpenClaw as context with the first reply.
  if (!cols('chats').includes('seed_context')) db.exec("ALTER TABLE chats ADD COLUMN seed_context TEXT NOT NULL DEFAULT ''");
  // Recordings a chat discusses (JSON array of ids), for Discuss and the interlinks.
  if (!cols('chats').includes('meeting_ids')) db.exec("ALTER TABLE chats ADD COLUMN meeting_ids TEXT NOT NULL DEFAULT ''");
  // A chat started from meetings: its full context (meeting-context.js), sent with the first message, then cleared.
  if (!cols('chats').includes('meeting_context')) db.exec("ALTER TABLE chats ADD COLUMN meeting_context TEXT NOT NULL DEFAULT ''");
  if (!cols('chats').includes('source_chat_ids')) db.exec("ALTER TABLE chats ADD COLUMN source_chat_ids TEXT NOT NULL DEFAULT ''");
  // Forked into its Telegram topic's session at this time (telegram-mirror.js); 0 = never.
  if (!cols('chats').includes('mirror_since')) db.exec('ALTER TABLE chats ADD COLUMN mirror_since INTEGER NOT NULL DEFAULT 0');
  // Deleted in Suslik: kept (so a resync from OpenClaw does not bring it back) but never shown.
  // The dashboard session a bot-made thread was imported from (bridge.js isBotThread); '' for other chats.
  if (!cols('chats').includes('spawned_key')) db.exec("ALTER TABLE chats ADD COLUMN spawned_key TEXT NOT NULL DEFAULT ''");
  if (!cols('messages').includes('hidden')) db.exec('ALTER TABLE messages ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0');
  // Owner message delivery to the bot: '' = taken, 'waiting' = in the outbox, 'failed' = gave up (delivery_error JSON).
  if (!cols('messages').includes('delivery')) db.exec("ALTER TABLE messages ADD COLUMN delivery TEXT NOT NULL DEFAULT ''");
  if (!cols('messages').includes('delivery_error')) db.exec("ALTER TABLE messages ADD COLUMN delivery_error TEXT NOT NULL DEFAULT ''");
  // Interactive cards (cards.js): the card the app sees on a bot message; an owner message's text for the bot when
  // it differs from what he sees (a card answer: "✓ Archive 12 of 40" shown, the structured answer sent).
  if (!cols('messages').includes('card')) db.exec("ALTER TABLE messages ADD COLUMN card TEXT NOT NULL DEFAULT ''");
  if (!cols('messages').includes('prompt')) db.exec("ALTER TABLE messages ADD COLUMN prompt TEXT NOT NULL DEFAULT ''");
  // Mini-apps (widgets.js): the small JSON the app sees; the document itself is in the widgets table.
  if (!cols('messages').includes('widget')) db.exec("ALTER TABLE messages ADD COLUMN widget TEXT NOT NULL DEFAULT ''");
  // The owner's Mac's local tools a run used (mac-tools.js): [{server, tool, summary, ok, ms}] as JSON, '' = none.
  if (!cols('messages').includes('local_tools')) db.exec("ALTER TABLE messages ADD COLUMN local_tools TEXT NOT NULL DEFAULT ''");
  // Replies (owner messages): the message replied to (same chat, 0 = none) and the part of it he selected, if any.
  // Favourites: when the owner starred the message, 0 if not; synced to every device.
  if (!cols('messages').includes('favourite_at')) db.exec('ALTER TABLE messages ADD COLUMN favourite_at INTEGER NOT NULL DEFAULT 0');
  if (!cols('messages').includes('reply_to')) db.exec('ALTER TABLE messages ADD COLUMN reply_to INTEGER NOT NULL DEFAULT 0');
  if (!cols('messages').includes('reply_quote')) db.exec("ALTER TABLE messages ADD COLUMN reply_quote TEXT NOT NULL DEFAULT ''");
  // @-mentions (mentions.js): the tokens of an owner message ([{ref, label, offset, length, t?}] as JSON), and the context
  // block the bot got for them (looked up once, the same on every retry).
  if (!cols('messages').includes('mentions')) db.exec("ALTER TABLE messages ADD COLUMN mentions TEXT NOT NULL DEFAULT ''");
  if (!cols('messages').includes('mention_context')) db.exec("ALTER TABLE messages ADD COLUMN mention_context TEXT NOT NULL DEFAULT ''");
  // The chat's long-press menu: no push for its replies; "Mark as unread" until it is opened or read.
  if (!cols('chats').includes('muted')) db.exec('ALTER TABLE chats ADD COLUMN muted INTEGER NOT NULL DEFAULT 0');
  if (!cols('chats').includes('marked_unread')) db.exec('ALTER TABLE chats ADD COLUMN marked_unread INTEGER NOT NULL DEFAULT 0');
  for (const [c, def] of CHAT_LOOK_COLUMNS) if (!cols('chats').includes(c)) db.exec(`ALTER TABLE chats ADD COLUMN ${c} ${def}`);
  // Pins and favourites, one truth for every device (pins.js). pin_rank: the chat's place among
  // its account's pinned chats (1 = top, 0 = not pinned); pin_at / favourite_changed_at: when the change that holds
  // now was made (ms; the newest change of an item wins, so a queued offline change never undoes a later one).
  if (!cols('chats').includes('pin_rank')) {
    db.exec('ALTER TABLE chats ADD COLUMN pin_rank INTEGER NOT NULL DEFAULT 0');
    // Chats pinned before there was an order keep the order the apps showed: last activity first.
    const pinned = db.prepare('SELECT id, user_id FROM chats WHERE pinned = 1 ORDER BY user_id, deleted, updated_at DESC, id DESC').all();
    const next = new Map();
    const set = db.prepare('UPDATE chats SET pin_rank = ? WHERE id = ?');
    for (const r of pinned) { const n = (next.get(r.user_id) || 0) + 1; next.set(r.user_id, n); set.run(n, r.id); }
  }
  if (!cols('chats').includes('pin_at')) db.exec('ALTER TABLE chats ADD COLUMN pin_at INTEGER NOT NULL DEFAULT 0');
  if (!cols('messages').includes('favourite_changed_at')) db.exec('ALTER TABLE messages ADD COLUMN favourite_changed_at INTEGER NOT NULL DEFAULT 0');
  // Chat ids start at 100 so they never collide with the app's own user id.
  const seq = db.prepare("SELECT seq FROM sqlite_sequence WHERE name = 'chats'").get();
  if (!seq) {
    db.prepare("INSERT INTO sqlite_sequence (name, seq) VALUES ('chats', 99)").run();
  }
  if (dbPath !== ':memory:') {
    try { fs.chmodSync(dbPath, 0o600); } catch { /* best effort */ }
  }
  return db;
}

export function nowSec () {
  return Math.floor(Date.now() / 1000);
}

/** Row -> API JSON (see docs/API.md). */
export function chatJson (row, lastMessage) {
  return {
    id: row.id,
    sessionKey: row.session_key,
    title: displayTitle(row),
    origin: row.origin,
    archived: !!row.archived,
    pinned: !!row.pinned,
    // Place among the account's pinned chats, 1 = top; 0 when not pinned.
    pinOrder: row.pinned ? (row.pin_rank || 0) : 0,
    muted: !!row.muted,
    markedUnread: !!row.marked_unread,
    readOnly: false, // every chat can be written in (Telegram-origin ones continue their own session)
    updatedAt: row.updated_at,
    lastReadId: row.last_read_id,
    unreadCount: row.unread_count ?? 0,
    meetingIds: row.meeting_ids ? JSON.parse(row.meeting_ids) : [],
    sourceChatIds: row.source_chat_ids ? JSON.parse(row.source_chat_ids) : [],
    lastMessage: lastMessage ? messageJson(lastMessage) : null,
    avatar: avatarJson(row),
  };
}

export function messageJson (row) {
  return {
    id: row.id,
    chatId: row.chat_id,
    role: row.role,
    text: row.text,
    date: row.date,
    streaming: !!row.streaming,
    clientId: row.client_id ?? null,
    attachments: JSON.parse(row.attachments || '[]'),
    ...deliveryJson(row),
    ...(row.card ? { card: JSON.parse(row.card) } : {}),
    ...(row.widget ? { widget: JSON.parse(row.widget) } : {}),
    ...(row.local_tools ? { localTools: JSON.parse(row.local_tools) } : {}),
    ...(row.favourite_at > 0 ? { favourite: true } : {}),
    ...(row.reply_to > 0 ? { replyTo: { messageId: row.reply_to, ...(row.reply_quote ? { quote: row.reply_quote } : {}) } } : {}),
    ...(row.mentions ? { mentions: mentionsJson(row.mentions) } : {}),
  };
}

/**
 * Owner messages only: `delivery` is "sent" (the bot has it), "waiting" (stored, the bot is unreachable; delivered
 * automatically when it is back) or "failed" with `deliveryError` in the API's error shape ({status, error}).
 */
function deliveryJson (row) {
  if (row.role !== 'user') return {};
  const delivery = row.delivery || 'sent';
  if (delivery !== 'failed') return { delivery };
  let err = null;
  try { err = JSON.parse(row.delivery_error || 'null'); } catch { /* fallback below */ }
  return { delivery, deliveryError: { status: err?.status || 503, error: err?.error || 'Not delivered to the bot' } };
}

export class Store {
  constructor (db) {
    this.db = db;
    this.q = {
      chatByKey: db.prepare('SELECT * FROM chats WHERE session_key = ?'),
      chatById: db.prepare('SELECT * FROM chats WHERE id = ? AND deleted = 0'),
      chats: db.prepare(`SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.chat_id = c.id AND m.role = 'assistant' AND m.hidden = 0 AND m.id > c.last_read_id) AS unread_count
                         FROM chats c WHERE deleted = 0 ORDER BY updated_at DESC`),
      insertChat: db.prepare(`INSERT INTO chats (session_key, session_id, title, origin, archived, created_at, updated_at, user_id)
                              VALUES (?, ?, ?, ?, ?, ?, ?, ?)`),
      lastMessage: db.prepare('SELECT * FROM messages WHERE chat_id = ? AND hidden = 0 ORDER BY id DESC LIMIT 1'),
      maxId: db.prepare('SELECT COALESCE(MAX(id), 0) AS m FROM messages WHERE chat_id = ?'),
      messageById: db.prepare('SELECT * FROM messages WHERE chat_id = ? AND id = ?'),
      messageByOc: db.prepare('SELECT * FROM messages WHERE chat_id = ? AND oc_id = ?'),
      messageByClient: db.prepare('SELECT * FROM messages WHERE chat_id = ? AND client_id = ?'),
      messagesBefore: db.prepare('SELECT * FROM messages WHERE chat_id = ? AND id < ? AND hidden = 0 ORDER BY id DESC LIMIT ?'),
      messagesAfter: db.prepare('SELECT * FROM messages WHERE chat_id = ? AND id > ? AND hidden = 0 ORDER BY id ASC LIMIT ?'),
      hideMessage: db.prepare('UPDATE messages SET hidden = 1 WHERE chat_id = ? AND id = ? AND hidden = 0'),
      unmapped: db.prepare(`SELECT * FROM messages WHERE chat_id = ? AND role = ? AND oc_id IS NULL ORDER BY id DESC LIMIT 20`),
      insertMessage: db.prepare(`INSERT INTO messages (chat_id, id, role, text, date, streaming, client_id, run_id, oc_id, attachments)
                                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`),
    };
  }

  tx (fn) {
    this.db.exec('BEGIN');
    try {
      const r = fn();
      this.db.exec('COMMIT');
      return r;
    } catch (e) {
      this.db.exec('ROLLBACK');
      throw e;
    }
  }

  chatByKey (key) { return this.q.chatByKey.get(key); }
  /** The chat imported from this bot-made session, also after it moved to its Telegram topic's session. */
  chatBySpawnedKey (key) { return this.db.prepare('SELECT * FROM chats WHERE spawned_key = ?').get(key); }
  chatById (id) { return this.q.chatById.get(id); }
  /** All live chats, or only those of one user. */
  chats (userId = null) {
    const all = this.q.chats.all();
    return userId == null ? all : all.filter((c) => c.user_id === userId);
  }

  chatWithUnread (id) {
    return this.q.chats.all().find((c) => c.id === id);
  }

  createChat ({ sessionKey, sessionId = null, title = '', origin = 'app', archived = false, at = nowSec(), userId = 1 }) {
    const r = this.q.insertChat.run(sessionKey, sessionId, title, origin, archived ? 1 : 0, at, at, userId);
    return this.chatById(Number(r.lastInsertRowid));
  }

  updateChat (id, fields) {
    const cols = Object.keys(fields);
    if (!cols.length) return this.chatById(id);
    const set = cols.map((c) => `${c} = ?`).join(', ');
    this.db.prepare(`UPDATE chats SET ${set} WHERE id = ?`).run(...cols.map((c) => fields[c]), id);
    return this.chatById(id);
  }

  lastMessage (chatId) { return this.q.lastMessage.get(chatId); }
  message (chatId, id) { return this.q.messageById.get(chatId, id); }
  messageByOc (chatId, ocId) { return this.q.messageByOc.get(chatId, ocId); }
  messageByClient (chatId, clientId) { return this.q.messageByClient.get(chatId, clientId); }
  unmapped (chatId, role) { return this.q.unmapped.all(chatId, role); }

  messagesBefore (chatId, beforeId, limit) {
    return this.q.messagesBefore.all(chatId, beforeId > 0 ? beforeId : Number.MAX_SAFE_INTEGER, limit).reverse();
  }

  /** Messages with ids above afterId, oldest first. */
  messagesAfter (chatId, afterId, limit) {
    return this.q.messagesAfter.all(chatId, Math.max(0, afterId), limit);
  }

  addMessage (chatId, { role, text = '', date = nowSec(), streaming = false, clientId = null, runId = null, ocId = null, attachments = [] }) {
    const id = this.q.maxId.get(chatId).m + 1;
    this.q.insertMessage.run(chatId, id, role, text, date, streaming ? 1 : 0, clientId, runId, ocId, JSON.stringify(attachments));
    return this.message(chatId, id);
  }

  updateMessage (chatId, id, fields) {
    const cols = Object.keys(fields);
    const set = cols.map((c) => `${c} = ?`).join(', ');
    this.db.prepare(`UPDATE messages SET ${set} WHERE chat_id = ? AND id = ?`).run(...cols.map((c) => fields[c]), chatId, id);
    return this.message(chatId, id);
  }
}
