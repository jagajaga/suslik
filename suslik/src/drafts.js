// SPDX-License-Identifier: AGPL-3.0-only

// What the owner has typed but not sent, per chat: one truth on the server for every device of the account (owner,
// 2026-11-18: "make unsent message also shared between devices"). A draft is the composer's text with its @-mention
// tokens (the send's `mentions` format), the message it replies to (with the quoted part), the pending comments on
// selected text, and the names of files picked on a device but not sent yet (the files stay on that device).
//
// Each change carries when it was made (`at`, ms, the device's clock, never later than the server's): per chat the
// newest change wins, so a draft queued on a device that was offline never undoes a newer one from another device.
// Clearing is a change like any other: the row stays as an empty draft with its time (a tombstone) so an older draft
// cannot come back; tombstones are forgotten after TOMBSTONE_DAYS. Sending a text message clears the chat's draft as
// of the send (an older draft goes, a newer one typed since on another device stays).
// feature: chats.sync.drafts
import { MentionError, mayMention, mentionsJson, normalizeMentions } from './mentions.js';
import { changeTime } from './pins.js';

export class DraftError extends Error {
  constructor (status, message) { super(message); this.status = status; }
}

export const TEXT_MAX = 100_000; // as a message
export const COMMENTS_MAX = 100;
export const COMMENT_TEXT_MAX = 10_000;
export const COMMENT_QUOTE_MAX = 4_000;
export const ATTACHMENTS_MAX = 20;
export const NAME_MAX = 255;
export const QUOTE_MAX = 1024; // a reply's quote, as a send
export const DRAFT_BYTES_MAX = 512 * 1024; // the whole stored draft
export const TOMBSTONE_DAYS = 30;

export function ensureDraftsTable (db) {
  db.exec(`CREATE TABLE IF NOT EXISTS drafts (
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    body TEXT NOT NULL DEFAULT '',          -- JSON {text, mentions, replyTo, comments, attachments}; '' = cleared
    updated_at INTEGER NOT NULL,            -- ms: when the change that holds now was made (newest wins)
    device_id INTEGER NOT NULL DEFAULT 0,   -- the device that made it
    device_name TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, chat_id)
  )`);
}

const json = (s, d) => { try { return JSON.parse(s); } catch { return d; } };
const str = (v) => (typeof v === 'string' ? v : '');
const posInt = (v) => { const n = Number(v); return Number.isSafeInteger(n) && n > 0 ? n : 0; };

/** A draft row as the apps get it. */
export function draftJson (row) {
  const b = row.body ? json(row.body, {}) : {};
  const comments = Array.isArray(b.comments) ? b.comments : [];
  const attachments = Array.isArray(b.attachments) ? b.attachments : [];
  const text = str(b.text);
  return {
    chatId: row.chat_id,
    text,
    mentions: mentionsJson(b.mentions || []),
    replyTo: b.replyTo ? { messageId: b.replyTo.messageId, ...(b.replyTo.quote ? { quote: b.replyTo.quote } : {}) } : null,
    comments,
    attachments,
    empty: !row.body,
    updatedAt: row.updated_at,
    deviceId: row.device_id,
    device: row.device_name,
  };
}

/** Whether nothing would be left to send. */
export function isEmptyDraft ({ text, replyTo, comments, attachments }) {
  return !String(text || '').trim() && !replyTo && !(comments || []).length && !(attachments || []).length;
}

/**
 * The draft a device sends, checked: `{ text, mentions?, replyTo?, comments?, attachments? }` → the stored form.
 * Mentions as a send's (normalized against the text; only what this account may mention); a reply or a comment on a
 * message not in this chat is dropped; too big → 413, malformed → 400.
 */
export function cleanDraft (store, chat, raw) {
  const b = raw && typeof raw === 'object' ? raw : {};
  if (b.text != null && typeof b.text !== 'string') throw new DraftError(400, 'text must be a string');
  const text = str(b.text);
  if (text.length > TEXT_MAX) throw new DraftError(413, 'Draft is too long');
  let mentions = [];
  try {
    mentions = normalizeMentions(text, b.mentions ?? null).filter((m) => mayMention(store, chat.user_id, m.ref)).map(({ type, ...m }) => m);
  } catch (e) {
    if (e instanceof MentionError) throw new DraftError(e.status, e.message);
    throw e;
  }
  const inChat = (id) => { const m = id ? store.message(chat.id, id) : null; return !!m && !m.hidden; };
  let replyTo = null;
  if (b.replyTo != null && b.replyTo !== 0 && b.replyTo !== '') {
    const id = posInt(typeof b.replyTo === 'object' ? b.replyTo.messageId : b.replyTo);
    if (!id) throw new DraftError(400, 'replyTo must name a message id');
    if (inChat(id)) {
      const quote = typeof b.replyTo === 'object' ? str(b.replyTo.quote).trim().slice(0, QUOTE_MAX) : '';
      replyTo = { messageId: id, ...(quote ? { quote } : {}) };
    }
  }
  if (b.comments != null && !Array.isArray(b.comments)) throw new DraftError(400, 'comments must be a list');
  if ((b.comments || []).length > COMMENTS_MAX) throw new DraftError(413, `At most ${COMMENTS_MAX} comments in a draft`);
  const comments = [];
  for (const c of b.comments || []) {
    if (!c || typeof c !== 'object') throw new DraftError(400, 'a comment must be an object');
    const messageId = posInt(c.messageId);
    if (!inChat(messageId)) continue;
    const id = str(c.id).slice(0, 64) || `c${messageId}-${comments.length}`;
    const quote = str(c.quote);
    const note = str(c.text);
    if (quote.length > COMMENT_QUOTE_MAX || note.length > COMMENT_TEXT_MAX) throw new DraftError(413, 'Comment is too long');
    const out = { id, messageId, quote, text: note };
    for (const k of ['start', 'end']) if (Number.isSafeInteger(c[k]) && c[k] >= 0) out[k] = c[k];
    for (const k of ['messageDate', 'savedAt']) if (Number.isFinite(c[k]) && c[k] > 0) out[k] = c[k];
    if (typeof c.fromBot === 'boolean') out.fromBot = c.fromBot;
    comments.push(out);
  }
  if (b.attachments != null && !Array.isArray(b.attachments)) throw new DraftError(400, 'attachments must be a list');
  if ((b.attachments || []).length > ATTACHMENTS_MAX) throw new DraftError(413, `At most ${ATTACHMENTS_MAX} attachments in a draft`);
  const attachments = [];
  for (const a of b.attachments || []) {
    const name = str(typeof a === 'string' ? a : a?.name).replace(/[\r\n]+/g, ' ').trim().slice(0, NAME_MAX);
    if (!name) continue;
    const size = typeof a === 'object' && Number.isSafeInteger(a.size) && a.size >= 0 ? a.size : null;
    attachments.push({ name, ...(size != null ? { size } : {}) });
  }
  const draft = { text, mentions, replyTo, comments, attachments };
  if (isEmptyDraft(draft)) return null;
  const body = JSON.stringify(draft);
  if (Buffer.byteLength(body) > DRAFT_BYTES_MAX) throw new DraftError(413, 'Draft is too big');
  return body;
}

export class Drafts {
  /** `emit(draftJson, userId)`: tells the account's devices (the `draft` event). */
  constructor ({ store, emit = () => {}, now = () => Date.now() }) {
    this.store = store;
    this.emit = emit;
    this.now = now;
    ensureDraftsTable(store.db);
    const db = store.db;
    this.q = {
      get: db.prepare('SELECT * FROM drafts WHERE user_id = ? AND chat_id = ?'),
      put: db.prepare(`INSERT INTO drafts (user_id, chat_id, body, updated_at, device_id, device_name) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (user_id, chat_id) DO UPDATE SET body = excluded.body, updated_at = excluded.updated_at,
        device_id = excluded.device_id, device_name = excluded.device_name`),
      stamp: db.prepare('UPDATE drafts SET updated_at = ? WHERE user_id = ? AND chat_id = ?'),
      all: db.prepare(`SELECT d.* FROM drafts d JOIN chats c ON c.id = d.chat_id AND c.user_id = d.user_id AND c.deleted = 0
        WHERE d.user_id = ? AND (d.body != '' OR d.updated_at >= ?) ORDER BY d.updated_at DESC`),
      prune: db.prepare("DELETE FROM drafts WHERE body = '' AND updated_at < ?"),
      dropChat: db.prepare('DELETE FROM drafts WHERE chat_id = ?'),
      dropUser: db.prepare('DELETE FROM drafts WHERE user_id = ?'),
    };
  }

  tombstoneSince () { return this.now() - TOMBSTONE_DAYS * 86_400_000; }

  /** Every draft of the account (live chats only), newest first; cleared ones of the last TOMBSTONE_DAYS with `empty`. */
  list (userId) {
    return this.q.all.all(userId, this.tombstoneSince()).map(draftJson);
  }

  /** The chat's draft (an empty one with updatedAt 0 when there never was one). */
  get (chat) {
    const row = this.q.get.get(chat.user_id, chat.id);
    return draftJson(row || { chat_id: chat.id, body: '', updated_at: 0, device_id: 0, device_name: '' });
  }

  /**
   * Sets the chat's draft as of `at` (ms) from `device` ({id, name}). An empty draft clears it. Returns
   * `{ draft, changed }`: unchanged when a newer change of this chat is in (the newer draft then) or the same content.
   */
  put (chat, raw, { at, device = null } = {}) {
    const when = changeTime(at, this.now());
    const body = cleanDraft(this.store, chat, raw) ?? '';
    return this.write(chat, body, when, device);
  }

  /** Clears the chat's draft as of `at`. */
  clear (chat, { at, device = null } = {}) {
    return this.write(chat, '', changeTime(at, this.now()), device);
  }

  write (chat, body, when, device) {
    const old = this.q.get.get(chat.user_id, chat.id);
    if (old && when < old.updated_at) return { draft: draftJson(old), changed: false };
    if ((old ? old.body : '') === body) {
      if (old) this.q.stamp.run(when, chat.user_id, chat.id);
      return { draft: draftJson(old ? { ...old, updated_at: when } : { chat_id: chat.id, body: '', updated_at: when, device_id: 0, device_name: '' }), changed: false };
    }
    this.q.put.run(chat.user_id, chat.id, body, when, device?.id || 0, String(device?.name || '').slice(0, 80));
    if (!body) this.q.prune.run(this.tombstoneSince());
    const draft = draftJson(this.q.get.get(chat.user_id, chat.id));
    this.emit(draft, chat.user_id);
    return { draft, changed: true };
  }

  /** A text message went out in the chat at `at`: the draft as of then goes (on every device). */
  clearOnSend (chat, at, device = null) {
    const old = this.q.get.get(chat.user_id, chat.id);
    if (!old || !old.body) return null;
    return this.clear(chat, { at, device }).changed ? true : null;
  }

  dropChat (chatId) { this.q.dropChat.run(chatId); }
  dropUser (userId) { this.q.dropUser.run(userId); }
}
