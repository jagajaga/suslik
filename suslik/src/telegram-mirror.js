// SPDX-License-Identifier: AGPL-3.0-only

// Telegram mirror: every Suslik chat of the owner also lives in a forum topic of his DM with the
// bot, so the whole conversation can be read (and continued) in Telegram.
//
// - Topic per chat, created on its first message and named (and renamed) after the chat.
// - New chats are TWO-WAY: their OpenClaw session is the topic's own Telegram session
//   (agent:<agent>:main:thread:<chat>:<topic>, the key OpenClaw gives a DM topic), so a message
//   written in the topic continues the same conversation and shows up in the app through the
//   ordinary transcript mirror. Existing chats are forked into such a session on their next
//   message (history kept for the bot). Meeting chats too: the meetings service is told the topic is about
//   their recordings, so the meeting-discuss-context hook (keyed on the topic of a
//   ...:thread:<chat>:<topic> session) loads them there as well.
// - A topic still copied one way (made before that, or its fork failed) is forked on the chat's next
//   message or when the gateway connects. If the owner already wrote in it, OpenClaw made a separate
//   session for the topic: it is not shown as a chat of its own, the fork replaces it (its
//   transcript stays in OpenClaw) and what it shows moves into the app chat.
// - Copied by the gateway with the Bot API: the owner's app messages ("📱 …", files as files)
//   and the bot's replies to them, final text only, after the run ends. Turns started in
//   Telegram are delivered there by OpenClaw itself and are never copied again. Bots do not
//   receive their own messages, so the copies never reach OpenClaw as input.
// - Chats that came from Telegram (a DM topic's session, or the main DM session) can be written in from the
//   app too: the owner's app messages and the replies to them are copied into that same topic (the DM root for
//   the main session), so the Telegram side stays complete. OpenClaw does not deliver those replies itself
//   (chat.send without `deliver` stays on its internal route).
// - Files: each file of a copied message goes to the topic once (tg_file_posts). A file that reaches a
//   message after its copy went out is posted on its own; one OpenClaw delivered to the topic itself
//   (its delivery-mirror row) is never posted again.
import fs from 'node:fs';
import { displayTitle } from './chat-look.js';
import { telegramView } from './cards.js';
import { escapeHtml, splitForTelegram, TG_CAPTION_LIMIT, mdToTelegramHtml, visibleLength } from './telegram-format.js';
import { mentionsJson, telegramMentions } from './mentions.js';
import { messageWords } from './answer-text.js';

export const TG_SCHEMA = `
CREATE TABLE IF NOT EXISTS tg_topics (
  chat_id INTEGER PRIMARY KEY,
  thread_id INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  shared INTEGER NOT NULL DEFAULT 0,       -- 1 = chat and topic are one OpenClaw session (two-way)
  created_at INTEGER NOT NULL
);
-- Suslik messages already copied into Telegram (each at most once).
CREATE TABLE IF NOT EXISTS tg_posts (
  chat_id INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  tg_ids TEXT NOT NULL DEFAULT '[]',
  at INTEGER NOT NULL,
  PRIMARY KEY (chat_id, message_id)
);
-- Files of copied messages already in Telegram (each at most once); tg_id NULL = delivered by OpenClaw itself.
CREATE TABLE IF NOT EXISTS tg_file_posts (
  chat_id INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  file_id TEXT NOT NULL,
  tg_id INTEGER,
  PRIMARY KEY (chat_id, message_id, file_id)
);
-- Transcript rows a chat inherited when it was forked into its topic session (already shown).
CREATE TABLE IF NOT EXISTS tg_forked_rows (
  chat_id INTEGER NOT NULL,
  oc_id TEXT NOT NULL,
  PRIMARY KEY (chat_id, oc_id)
);
CREATE TABLE IF NOT EXISTS user_settings (
  user_id INTEGER NOT NULL,
  key TEXT NOT NULL,
  value TEXT NOT NULL,
  PRIMARY KEY (user_id, key)
);
`;

const OWNER = 1;
/** A meeting chat's own session (made before meeting chats used their topic's session). */
export const isMeetingKey = (key) => /:suslik:meeting:/.test(String(key || ''));
/** Links Telegram cannot open (suslik://meeting/…): their label only. */
export const withoutAppLinks = (md) => md.replace(/\[([^\]\n]+)\]\((?!https?:)[a-z][a-z0-9+.-]*:[^)\s]*\)/gi, '$1');
const MEDIA_UPLOAD_MAX = 50 * 2 ** 20; // Bot API upload limit
const PHOTO_MAX = 10 * 2 ** 20;
/** A topic's thread, or none: the DM root (the main session). */
const threadParam = (threadId) => (threadId == null ? {} : { message_thread_id: threadId });
/** A Telegram reply to one of our copies; still sent when that message was deleted in Telegram meanwhile. */
const replyParam = (messageId) => (messageId ? { reply_parameters: { message_id: messageId, allow_sending_without_reply: true } } : {});
const nowSec = () => Math.floor(Date.now() / 1000);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export class TelegramError extends Error {
  constructor (method, status, description, retryAfter = 0) {
    super(`telegram ${method}: ${status} ${description}`);
    this.status = status;
    this.description = description;
    this.retryAfter = retryAfter;
  }
}

/** Minimal Bot API client (JSON calls and multipart uploads). Never logs the token. */
export class TelegramApi {
  constructor ({ token, apiBase = 'https://api.telegram.org', fetchImpl = globalThis.fetch }) {
    this.token = token;
    this.apiBase = apiBase.replace(/\/$/, '');
    this.fetch = fetchImpl;
  }

  async call (method, params = {}, file = null) {
    for (let attempt = 0; ; attempt++) {
      let body;
      let headers = {};
      if (file) {
        body = new FormData();
        for (const [k, v] of Object.entries(params)) if (v != null) body.append(k, typeof v === 'object' ? JSON.stringify(v) : String(v));
        body.append(file.field, await fs.openAsBlob(file.path, { type: file.mime || 'application/octet-stream' }), file.name);
      } else {
        body = JSON.stringify(params);
        headers = { 'content-type': 'application/json' };
      }
      const res = await this.fetch(`${this.apiBase}/bot${this.token}/${method}`, { method: 'POST', body, headers, signal: AbortSignal.timeout(file ? 300_000 : 30_000) });
      const j = await res.json().catch(() => ({}));
      if (j.ok) return j.result;
      const retryAfter = Number(j.parameters?.retry_after) || 0;
      if (res.status === 429 && attempt < 3 && retryAfter <= 60) {
        await sleep(retryAfter * 1000 + 250);
        continue;
      }
      throw new TelegramError(method, res.status, j.description || res.statusText, retryAfter);
    }
  }
}

/** Whether a stored owner message sent from an app started this run (the message carries the run's id). */
export function startedInApp (db, chatId, runId) {
  return !!runId && !!db.prepare("SELECT 1 FROM messages WHERE chat_id = ? AND role = 'user' AND client_id IS NOT NULL AND (run_id = ? OR client_id = ?)").get(chatId, runId, runId);
}

export class TelegramMirror {
  /**
   * @param api TelegramApi (or a stand-in with call(method, params, file))
   * @param oc the OpenClaw client (sessions.create / chat.history for forks)
   */
  constructor ({ store, files = null, api, oc, config, log = () => {} }) {
    this.store = store;
    this.db = store.db;
    this.files = files;
    this.api = api;
    this.oc = oc;
    this.cfg = config.telegramMirror;
    this.agentId = config.openclaw.agentId;
    this.log = log;
    this.queues = new Map();
    this.renameTimers = new Map();
    this.flushTimers = new Map();
    /** Runs started by a message from the app: chatId:runId. */
    this.appRuns = new Set();
    /** One-way topics the owner wrote in from Telegram: chatId -> timer (forked once that session is quiet). */
    this.adoptTimers = new Map();
    this.db.exec(TG_SCHEMA);
  }

  get configured () {
    return !!(this.cfg?.enabled && this.cfg.token && this.cfg.chatId);
  }

  /** The owner's own switch (Settings → Chats), on unless he turned it off. */
  isOn (userId = OWNER) {
    if (!this.configured || userId !== OWNER) return false;
    const v = this.db.prepare("SELECT value FROM user_settings WHERE user_id = ? AND key = 'telegramMirror'").get(userId)?.value;
    return v !== '0';
  }

  setOn (userId, on) {
    this.db.prepare("INSERT INTO user_settings (user_id, key, value) VALUES (?, 'telegramMirror', ?) ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value").run(userId, on ? '1' : '0');
  }

  settingsJson (userId) {
    return { available: this.configured && userId === OWNER, enabled: this.isOn(userId) };
  }

  /** Mirrored at all: the owner's app chats (Telegram-origin chats already are in Telegram). */
  covers (chat) {
    return !!chat && chat.origin === 'app' && chat.user_id === OWNER && !chat.deleted && this.isOn(chat.user_id);
  }

  topic (chatId) {
    return this.db.prepare('SELECT * FROM tg_topics WHERE chat_id = ?').get(chatId);
  }

  /**
   * A Telegram-origin chat of the owner (written in from the app): where its copies go, its own topic
   * ({thread_id}) or the DM root for the main session ({thread_id: null}). Null for anything else.
   */
  nativeTarget (chat) {
    if (!chat || chat.origin !== 'telegram' || chat.user_id !== OWNER || chat.deleted || !this.isOn(OWNER)) return null;
    const thread = this.threadOfKey(chat.session_key);
    if (thread != null) return { thread_id: thread };
    if (chat.session_key === `agent:${this.agentId}:main`) return { thread_id: null };
    return null;
  }

  /** Where a chat's copies go: an app chat's topic, a Telegram-origin chat's own topic or DM; null = not copied. */
  target (chat) {
    if (!chat) return null;
    if (chat.origin === 'telegram') return this.nativeTarget(chat);
    return this.covers(chat) ? this.topic(chat.id) || null : null;
  }

  /** OpenClaw's session key for a topic of the bot DM (dmScope main). */
  sessionKeyFor (threadId) {
    return this.cfg.topicKey.replace('{agent}', this.agentId).replace('{chat}', this.cfg.chatId).replace('{thread}', String(threadId));
  }

  /** Topic id of one of the bot DM's topic sessions (sessionKeyFor's inverse), else null. */
  threadOfKey (key) {
    if (!this.topicKeyRe) {
      const esc = (t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const src = esc(this.cfg.topicKey).replace(esc('{agent}'), () => esc(this.agentId)).replace(esc('{chat}'), () => esc(String(this.cfg.chatId))).replace(esc('{thread}'), () => '([0-9]+)');
      this.topicKeyRe = new RegExp(`^${src}$`);
    }
    const m = this.topicKeyRe.exec(String(key || ''));
    return m ? Number(m[1]) : null;
  }

  static topicName (title) {
    const t = String(title || '').replace(/\s+/g, ' ').trim() || 'Suslik';
    return t.length > 128 ? t.slice(0, 127) + '…' : t;
  }

  async createTopic (chatId, title, shared) {
    const name = TelegramMirror.topicName(title);
    const r = await this.api.call('createForumTopic', { chat_id: this.cfg.chatId, name });
    const threadId = Number(r.message_thread_id);
    this.db.prepare('INSERT OR REPLACE INTO tg_topics (chat_id, thread_id, title, shared, created_at) VALUES (?, ?, ?, ?, ?)').run(chatId, threadId, name, shared ? 1 : 0, nowSec());
    this.log(`telegram mirror: chat ${chatId} -> topic ${threadId}${shared ? ' (shared session)' : ''}`);
    return threadId;
  }

  /**
   * A draft chat about to get its OpenClaw session: make its topic and return the topic's session
   * key, so the app chat and the Telegram topic are one conversation. Null = mirror off or
   * Telegram unreachable (the chat gets an ordinary session and is mirrored one way later).
   */
  async sessionKeyForNewChat (chat, titleHint) {
    if (!this.covers(chat)) return null;
    const existing = this.topic(chat.id);
    // A draft whose first send waited for the bot (outbox): the topic made then still holds its session.
    if (existing) return existing.shared ? this.sessionKeyFor(existing.thread_id) : null;
    try {
      const threadId = await this.createTopic(chat.id, displayTitle(chat) || titleHint, true);
      return this.sessionKeyFor(threadId);
    } catch (e) {
      this.log(`telegram mirror: topic for chat ${chat.id}: ${e.message}`);
      return null;
    }
  }

  /** The new session failed to start: the topic does not hold the chat's session after all. */
  markOneWay (chatId) {
    this.db.prepare('UPDATE tg_topics SET shared = 0 WHERE chat_id = ?').run(chatId);
  }

  /**
   * Before a message is sent in an existing chat: make its topic if it has none, announce it, and fork
   * the chat's session into the topic's session so Telegram can continue it (a meeting chat's topic is
   * first bound to its recordings). A topic still copied one way is forked now. Returns the chat row
   * (with its new session key if forked).
   */
  async attach (chat, bridge) {
    if (!this.covers(chat)) return chat;
    if (chat.session_key.startsWith('draft:')) return chat;
    const existing = this.topic(chat.id);
    if (existing) return existing.shared ? chat : this.upgrade(chat, bridge, { announce: true });
    const title = displayTitle(chat);
    let threadId;
    try {
      threadId = await this.createTopic(chat.id, title, false);
    } catch (e) {
      this.log(`telegram mirror: topic for chat ${chat.id}: ${e.message}`);
      return chat;
    }
    const forked = await this.tryFork(chat, threadId, bridge);
    const note = forked
      ? `📱 <b>Mirroring started</b> for the Suslik chat «${escapeHtml(title || 'Untitled')}». Earlier messages stay in Suslik; you can continue here.`
      : `📱 <b>Mirroring started</b> for the Suslik chat «${escapeHtml(title || 'Untitled')}». Earlier messages stay in Suslik. Messages written here start a separate conversation; reply in Suslik to continue this one.`;
    await this.post(threadId, [note]).catch((e) => this.log(`telegram mirror: note for chat ${chat.id}: ${e.message}`));
    return forked || chat;
  }

  /**
   * A chat whose topic is copied one way: fork it into the topic's session now (the chat unchanged if it cannot).
   * `announce`: say so in the topic (only when he is sending from the app, never from a background pass).
   */
  async upgrade (chat, bridge, { announce = false } = {}) {
    const t = this.topic(chat.id);
    if (!t || t.shared || !this.covers(chat) || chat.session_key.startsWith('draft:')) return chat;
    const forked = await this.tryFork(chat, t.thread_id, bridge);
    if (!forked || !announce) return forked || chat;
    const title = displayTitle(forked);
    await this.post(t.thread_id, [`📱 This topic now continues the Suslik chat «${escapeHtml(title || 'Untitled')}»: write here or in Suslik, it is one conversation.`])
      .catch((e) => this.log(`telegram mirror: note for chat ${chat.id}: ${e.message}`));
    return forked;
  }

  /** Every covered chat whose topic is still one way (run when the gateway connects). */
  async upgradeAll (bridge) {
    const rows = this.db.prepare('SELECT chat_id FROM tg_topics WHERE shared = 0').all();
    for (const { chat_id: id } of rows) {
      const chat = this.store.chatById(id);
      if (chat && this.covers(chat)) await this.upgrade(chat, bridge).catch((e) => this.log(`telegram mirror: upgrade of chat ${id}: ${e.message}`));
    }
  }

  async tryFork (chat, threadId, bridge) {
    if (!this.cfg.fork || !bridge?.connected) return null;
    try {
      // The meeting hook finds a topic's recordings in the meetings service by the topic id: bind it first.
      if (isMeetingKey(chat.session_key)) await bridge.bindMeetingThread(chat, threadId);
      return await this.fork(chat, threadId, bridge);
    } catch (e) {
      this.log(`telegram mirror: fork of chat ${chat.id}: ${e.message}`);
      return null;
    }
  }

  async fork (chat, threadId, bridge) {
    const key = this.sessionKeyFor(threadId);
    const r = await this.oc.request('sessions.create', { agentId: this.agentId, key, parentSessionKey: chat.session_key, fork: true });
    if (!r?.key) throw new Error('no session');
    // Rows the fork copied are on screen already (under the old session's ids): never again.
    const h = await this.oc.request('chat.history', { sessionKey: r.key, agentId: this.agentId, limit: 1000 }).catch(() => null);
    const ins = this.db.prepare('INSERT OR IGNORE INTO tg_forked_rows (chat_id, oc_id) VALUES (?, ?)');
    for (const m of h?.messages || []) if (m?.__openclaw?.id) ins.run(chat.id, String(m.__openclaw.id));
    clearTimeout(this.adoptTimers.get(chat.id));
    this.adoptTimers.delete(chat.id);
    let merged = null;
    const fresh = this.store.tx(() => {
      // The owner wrote in the topic before it was shared: that separate session's chat joins this one.
      const other = this.store.chatByKey(r.key);
      if (other && other.id !== chat.id) merged = this.mergeInto(chat, other);
      this.db.prepare('UPDATE tg_topics SET shared = 1 WHERE chat_id = ?').run(chat.id);
      return this.store.updateChat(chat.id, { session_key: r.key, session_id: r.sessionId || null, mirror_since: nowSec() });
    });
    if (merged) {
      bridge.subscribed?.delete(r.key); // subscribed for the old chat: the same key again, for this one
      bridge.emit('chat.deleted', { chatId: merged.from }, merged.userId);
      for (const m of merged.added) bridge.emitMessage(m);
      bridge.emitChat(fresh);
    }
    await bridge.subscribe(fresh);
    this.log(`telegram mirror: chat ${chat.id} forked into its topic session`);
    return fresh;
  }

  /**
   * The chat Suslik showed for a topic's own Telegram session (the owner wrote there while it was copied
   * one way): its messages are appended to the app chat, and it is hidden. OpenClaw keeps its transcript.
   */
  mergeInto (chat, other) {
    const rows = this.db.prepare('SELECT * FROM messages WHERE chat_id = ? AND hidden = 0 ORDER BY id').all(other.id);
    const added = [];
    for (const m of rows) {
      let atts = [];
      try { atts = JSON.parse(m.attachments || '[]'); } catch { /* none */ }
      added.push(this.store.addMessage(chat.id, { role: m.role, text: m.text, date: m.date, attachments: atts }));
    }
    // session_key is unique: the merged chat lets go of the topic's key.
    this.store.updateChat(other.id, { deleted: 1, session_key: `merged:${chat.id}:${other.id}:${other.session_key}` });
    this.log(`telegram mirror: chat ${other.id} (${rows.length} messages) merged into chat ${chat.id}`);
    return { from: other.id, userId: other.user_id, added };
  }

  /**
   * A Telegram session Suslik does not know: the topic's own session of an app chat copied one way (the
   * owner wrote in its topic). True = not a chat of its own; the app chat is forked into it once that
   * session has been quiet for a while (not under a running turn).
   */
  claimsTopicSession (key, bridge) {
    this.bridge ??= bridge;
    const thread = this.threadOfKey(key);
    if (thread == null) return false;
    const t = this.db.prepare('SELECT * FROM tg_topics WHERE thread_id = ?').get(thread);
    const chat = t && this.store.chatById(t.chat_id);
    if (!chat || chat.deleted || t.shared || !this.covers(chat)) return false;
    this.scheduleAdopt(chat.id);
    return true;
  }

  scheduleAdopt (chatId, delayMs = this.cfg.adoptDelayMs) {
    clearTimeout(this.adoptTimers.get(chatId));
    const timer = setTimeout(() => {
      this.adoptTimers.delete(chatId);
      const chat = this.store.chatById(chatId);
      if (!chat || !this.bridge) return;
      this.enqueue(chatId, async () => {
        const fresh = await this.upgrade(chat, this.bridge);
        // Refused (a turn still running, the bot away): try again later.
        if (fresh === chat && !this.topic(chatId)?.shared) this.scheduleAdopt(chatId);
      });
    }, delayMs);
    timer.unref?.();
    this.adoptTimers.set(chatId, timer);
  }

  /** Transcript row a forked chat already shows under its old id. */
  isForkedRow (chatId, ocId) {
    return !!ocId && !!this.db.prepare('SELECT 1 FROM tg_forked_rows WHERE chat_id = ? AND oc_id = ?').get(chatId, String(ocId));
  }

  // --- copying ---

  enqueue (chatId, job) {
    const prev = this.queues.get(chatId) || Promise.resolve();
    const next = prev.then(job).catch((e) => this.log(`telegram mirror: chat ${chatId}: ${e.message}`));
    this.queues.set(chatId, next);
    next.finally(() => { if (this.queues.get(chatId) === next) this.queues.delete(chatId); });
    return next;
  }

  // --- interactive cards (cards.js): each card is a message of its own after the reply's copy ---

  /** A card reached its message: posted to the topic once the run's copy is out (settle + a little). */
  cardAttached (chatId, cardId, delayMs = (this.cfg.settleMs || 0) + (this.cfg.cardDelayMs ?? 500)) {
    if (!this.covers(this.store.chatById(chatId))) return;
    const t = setTimeout(() => this.enqueue(chatId, () => this.postCard(chatId, cardId)), delayMs);
    t.unref?.();
  }

  cardRow (cardId) {
    return this.db.prepare('SELECT * FROM cards WHERE id = ?').get(cardId);
  }

  cardTelegramView (c) {
    return telegramView(c.id, JSON.parse(c.spec), { state: c.state, answer: c.answer ? JSON.parse(c.answer) : null, draft: c.draft ? JSON.parse(c.draft) : null });
  }

  async postCard (chatId, cardId) {
    const topic = this.topic(chatId);
    const card = this.cardRow(cardId);
    if (!topic || !card) return;
    // The reply it belongs to goes first (the run's copy may not have gone out yet).
    const msg = card.message_id != null ? this.store.message(chatId, card.message_id) : null;
    if (msg?.run_id && this.isAppRun(chatId, msg.run_id)) await this.flushRun(chatId, msg.run_id);
    if (this.db.prepare('UPDATE cards SET tg_message_id = -1 WHERE id = ? AND tg_message_id IS NULL').run(cardId).changes === 0) return;
    const v = this.cardTelegramView(this.cardRow(cardId));
    try {
      const r = await this.api.call('sendMessage', {
        chat_id: this.cfg.chatId, message_thread_id: topic.thread_id, text: v.html, parse_mode: 'HTML', link_preview_options: { is_disabled: true },
        ...(v.keyboard ? { reply_markup: { inline_keyboard: v.keyboard } } : {}),
      });
      this.db.prepare('UPDATE cards SET tg_message_id = ? WHERE id = ?').run(r?.message_id ?? null, cardId);
    } catch (e) {
      this.db.prepare('UPDATE cards SET tg_message_id = NULL WHERE id = ?').run(cardId);
      throw e;
    }
  }

  /** Toggles or an answer: the Telegram copy shows it (an answered card loses its buttons). */
  cardChanged (chatId, cardId) {
    if (!this.configured) return null;
    return this.enqueue(chatId, async () => {
      const c = this.cardRow(cardId);
      if (!c || !(c.tg_message_id > 0)) return;
      const v = this.cardTelegramView(c);
      try {
        await this.api.call('editMessageText', {
          chat_id: this.cfg.chatId, message_id: c.tg_message_id, text: v.html, parse_mode: 'HTML', link_preview_options: { is_disabled: true },
          ...(v.keyboard ? { reply_markup: { inline_keyboard: v.keyboard } } : {}),
        });
      } catch (e) {
        if (!/not modified/i.test(e.description || e.message || '')) throw e;
      }
    });
  }

  // --- mini-apps (widgets.js): the title and a link, a message of its own after the reply's copy ---

  widgetAttached (chatId, widgetId, delayMs = (this.cfg.settleMs || 0) + (this.cfg.cardDelayMs ?? 500)) {
    if (!this.covers(this.store.chatById(chatId))) return;
    const t = setTimeout(() => this.enqueue(chatId, () => this.postWidget(chatId, widgetId)), delayMs);
    t.unref?.();
  }

  async postWidget (chatId, widgetId) {
    const topic = this.topic(chatId);
    const widgets = this.widgets;
    const w = widgets?.row(widgetId);
    if (!topic || !w) return;
    const msg = w.message_id != null ? this.store.message(chatId, w.message_id) : null;
    if (msg?.run_id && this.isAppRun(chatId, msg.run_id)) await this.flushRun(chatId, msg.run_id);
    if (this.db.prepare('UPDATE widgets SET tg_posted = 1 WHERE id = ? AND tg_posted = 0').run(widgetId).changes === 0) return;
    await this.api.call('sendMessage', {
      chat_id: this.cfg.chatId, message_thread_id: topic.thread_id, text: widgets.telegramHtml(w, escapeHtml), parse_mode: 'HTML', link_preview_options: { is_disabled: true },
    });
  }

  /** Claims a message for copying; false if it was copied (or is being copied) already. */
  claim (chatId, messageId) {
    return this.db.prepare('INSERT OR IGNORE INTO tg_posts (chat_id, message_id, at) VALUES (?, ?, ?)').run(chatId, messageId, nowSec()).changes > 0;
  }

  /** The owner's message sent from the app; runIds = the OpenClaw runs it starts. */
  userMessage (chat, msg, runIds = []) {
    if (!this.covers(chat) && !this.nativeTarget(chat)) return null;
    for (const r of runIds) if (r) this.appRuns.add(`${chat.id}:${r}`);
    return this.enqueue(chat.id, () => this.copy(chat.id, msg.id, '📱 '));
  }

  noteAppRun (chatId, runId) {
    if (runId) this.appRuns.add(`${chatId}:${runId}`);
  }

  /** A run the app started (its user message carries the run's id). */
  isAppRun (chatId, runId) {
    if (!runId) return false;
    if (this.appRuns.has(`${chatId}:${runId}`)) return true;
    return startedInApp(this.db, chatId, runId);
  }

  /** A run ended (or a late transcript row of it arrived): copy its replies once settled. */
  runFinished (chatId, runId, delayMs = this.cfg.settleMs) {
    const chat = this.store.chatById(chatId);
    if (!this.target(chat) || !this.isAppRun(chatId, runId)) return;
    const key = `${chatId}:${runId}`;
    clearTimeout(this.flushTimers.get(key));
    this.flushTimers.set(key, setTimeout(() => {
      this.flushTimers.delete(key);
      this.enqueue(chatId, () => this.flushRun(chatId, runId));
    }, delayMs));
  }

  async flushRun (chatId, runId) {
    const rows = this.db.prepare(`SELECT * FROM messages WHERE chat_id = ? AND role = 'assistant' AND run_id = ? AND streaming = 0 AND hidden = 0
      AND id NOT IN (SELECT message_id FROM tg_posts WHERE chat_id = ?) ORDER BY id`).all(chatId, runId, chatId);
    for (const m of rows) await this.copy(chatId, m.id, '');
  }

  async copy (chatId, messageId, prefix) {
    const chat = this.store.chatById(chatId);
    const topic = chat?.origin === 'telegram' ? this.nativeTarget(chat) : this.topic(chatId);
    const msg = this.store.message(chatId, messageId);
    if (!topic || !msg || msg.hidden) return;
    if (!this.claim(chatId, messageId)) return;
    try {
      const ids = await this.postMessage(topic.thread_id, msg, prefix, chatId, this.telegramIdOf(chatId, msg.reply_to));
      this.db.prepare('UPDATE tg_posts SET tg_ids = ? WHERE chat_id = ? AND message_id = ?').run(JSON.stringify(ids), chatId, messageId);
    } catch (e) {
      this.db.prepare('DELETE FROM tg_posts WHERE chat_id = ? AND message_id = ?').run(chatId, messageId);
      throw e;
    }
  }

  /** The Telegram copy of a Suslik message (its first part), or null when it was not copied by the mirror. */
  telegramIdOf (chatId, messageId) {
    if (!(messageId > 0)) return null;
    const row = this.db.prepare('SELECT tg_ids FROM tg_posts WHERE chat_id = ? AND message_id = ?').get(chatId, messageId);
    let ids = [];
    try { ids = JSON.parse(row?.tg_ids || '[]'); } catch { /* none */ }
    return Number.isInteger(ids[0]) ? ids[0] : null;
  }

  /** Claims one file of a message for the topic; false if it is there already. */
  claimFile (chatId, messageId, fileId) {
    return this.db.prepare('INSERT OR IGNORE INTO tg_file_posts (chat_id, message_id, file_id) VALUES (?, ?, ?)').run(chatId, messageId, String(fileId)).changes > 0;
  }

  /**
   * Files that reached a message after its copy went out (or a repair): each posted to the topic on its
   * own, once. Messages the mirror did not copy (Telegram-started turns, not copied yet) are left alone.
   */
  filesAdded (chatId, messageId) {
    const chat = this.store.chatById(chatId);
    if (!this.target(chat)) return null;
    return this.enqueue(chatId, async () => {
      if (!this.db.prepare('SELECT 1 FROM tg_posts WHERE chat_id = ? AND message_id = ?').get(chatId, messageId)) return;
      const msg = this.store.message(chatId, messageId);
      const topic = this.target(this.store.chatById(chatId));
      if (!msg || msg.hidden || !topic) return;
      let atts = [];
      try { atts = JSON.parse(msg.attachments || '[]'); } catch { /* none */ }
      for (const a of atts) {
        if (!a.fileId || !this.claimFile(chatId, messageId, a.fileId)) continue;
        try {
          const id = await this.postFile(topic.thread_id, a, this.files?.row(a.fileId) || null, null);
          this.db.prepare('UPDATE tg_file_posts SET tg_id = ? WHERE chat_id = ? AND message_id = ? AND file_id = ?').run(id ?? null, chatId, messageId, String(a.fileId));
        } catch (e) {
          this.db.prepare('DELETE FROM tg_file_posts WHERE chat_id = ? AND message_id = ? AND file_id = ?').run(chatId, messageId, String(a.fileId));
          throw e;
        }
      }
    });
  }

  /** A message OpenClaw delivered to the topic itself (with its files): never copied by the mirror. */
  deliveredByOpenClaw (chatId, messageId) {
    if (!this.topic(chatId)?.shared && !this.nativeTarget(this.store.chatById(chatId))) return;
    this.claim(chatId, messageId);
    const msg = this.store.message(chatId, messageId);
    let atts = [];
    try { atts = JSON.parse(msg?.attachments || '[]'); } catch { /* none */ }
    for (const a of atts) if (a.fileId) this.claimFile(chatId, messageId, a.fileId);
  }

  /**
   * One Suslik message -> Telegram messages (text split to the limit, then each file). `replyToTg`: the Telegram
   * message the first of them answers (an app reply whose target was copied), else none.
   */
  async postMessage (threadId, msg, prefix, chatId = msg.chat_id, replyToTg = null) {
    // @-mentions bold (mentions.js telegramMentions), before trimming so their offsets hold.
    const text = withoutAppLinks((msg.mentions ? telegramMentions(String(msg.text || ''), mentionsJson(msg.mentions)) : messageWords(msg)).trim());
    let atts = [];
    try { atts = JSON.parse(msg.attachments || '[]'); } catch { /* none */ }
    const ids = [];
    const files = atts.map((a) => ({ a, row: a.fileId ? this.files?.row(a.fileId) : null }));
    // A short text rides as the first file's caption.
    let caption = null;
    if (files.length && text) {
      const html = escapeHtml(prefix) + mdToTelegramHtml(text);
      if (visibleLength(html) <= TG_CAPTION_LIMIT) caption = html;
    }
    // Only the first Telegram message is the reply.
    let reply = replyToTg;
    const takeReply = () => {
      const r = reply;
      reply = null;
      return r;
    };
    if (!caption) {
      const parts = text ? splitForTelegram(text) : [];
      if (parts.length && prefix) parts[0] = escapeHtml(prefix) + parts[0];
      if (parts.length) ids.push(...await this.post(threadId, parts, takeReply()));
    }
    let first = true;
    for (const { a, row } of files) {
      const cap = first ? (caption ?? (prefix ? escapeHtml(prefix.trim()) : null)) : null;
      first = false;
      // Already in the topic (posted on its own earlier, or delivered by OpenClaw): not again.
      if (a.fileId && chatId != null && !this.claimFile(chatId, msg.id, a.fileId)) {
        if (cap && caption) ids.push(...await this.post(threadId, [caption], takeReply()));
        continue;
      }
      let id;
      try {
        id = await this.postFile(threadId, a, row, cap, takeReply());
      } catch (e) {
        if (a.fileId && chatId != null) this.db.prepare('DELETE FROM tg_file_posts WHERE chat_id = ? AND message_id = ? AND file_id = ?').run(chatId, msg.id, String(a.fileId));
        throw e;
      }
      if (a.fileId && chatId != null) this.db.prepare('UPDATE tg_file_posts SET tg_id = ? WHERE chat_id = ? AND message_id = ? AND file_id = ?').run(id ?? null, chatId, msg.id, String(a.fileId));
      ids.push(id);
    }
    return ids.filter(Boolean);
  }

  async post (threadId, htmlParts, replyToTg = null) {
    const ids = [];
    for (const [i, html] of htmlParts.entries()) {
      const base = { chat_id: this.cfg.chatId, ...threadParam(threadId), link_preview_options: { is_disabled: true }, ...replyParam(i === 0 ? replyToTg : null) };
      let r;
      try {
        r = await this.api.call('sendMessage', { ...base, text: html, parse_mode: 'HTML' });
      } catch (e) {
        if (e.status !== 400 || !/parse|entit|tag/i.test(e.description || '')) throw e;
        // Markup Telegram refuses: the same words as plain text.
        r = await this.api.call('sendMessage', { ...base, text: html.replace(/<[^>]+>/g, '').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&amp;/g, '&') });
      }
      ids.push(r?.message_id);
    }
    return ids;
  }

  async postFile (threadId, a, row, caption, replyToTg = null) {
    const base = { chat_id: this.cfg.chatId, ...threadParam(threadId), ...(caption ? { caption, parse_mode: 'HTML' } : {}), ...replyParam(replyToTg) };
    // A managed bot file: Suslik's copy is fetched from OpenClaw first.
    if (row?.origin === 'managed' && this.files?.ensureLocal) {
      await this.files.ensureLocal(row).catch((e) => this.log(`telegram mirror: bot file ${row.id}: ${e.message}`));
      row = this.files.row(row.id) || row;
    }
    const abs = row && this.files ? this.files.absPath(row) : null;
    const size = row?.size ?? a.size ?? 0;
    if (!abs || a.missing || !fs.existsSync(abs) || size > MEDIA_UPLOAD_MAX) {
      const why = size > MEDIA_UPLOAD_MAX ? 'too large for Telegram, open it in Suslik' : 'not available';
      const r = await this.post(threadId, [`${caption ? caption + '\n' : ''}📎 ${escapeHtml(a.name || 'file')} (${why})`], replyToTg);
      return r[0];
    }
    const mime = row.mime || a.mimeType || 'application/octet-stream';
    let method = 'sendDocument';
    let field = 'document';
    if (/^image\/(jpeg|png|webp)$/.test(mime) && size <= PHOTO_MAX) [method, field] = ['sendPhoto', 'photo'];
    else if (mime === 'audio/ogg' || mime === 'audio/opus') [method, field] = ['sendVoice', 'voice'];
    else if (mime === 'video/mp4') [method, field] = ['sendVideo', 'video'];
    else if (/^audio\/(mpeg|mp4|aac|x-m4a)$/.test(mime)) [method, field] = ['sendAudio', 'audio'];
    try {
      const r = await this.api.call(method, base, { field, path: abs, name: row.name || a.name || 'file', mime });
      return r?.message_id;
    } catch (e) {
      if (method === 'sendDocument') throw e;
      const r = await this.api.call('sendDocument', base, { field: 'document', path: abs, name: row.name || a.name || 'file', mime });
      return r?.message_id;
    }
  }

  // --- names ---

  /** Chat changed (title, auto name): rename its topic to match, a moment later. */
  chatChanged (chat) {
    const topic = chat && this.topic(chat.id);
    if (!topic || !this.covers(chat)) return;
    const name = TelegramMirror.topicName(displayTitle(chat));
    if (name === topic.title) return;
    clearTimeout(this.renameTimers.get(chat.id));
    this.renameTimers.set(chat.id, setTimeout(() => {
      this.renameTimers.delete(chat.id);
      this.enqueue(chat.id, async () => {
        const t = this.topic(chat.id);
        if (!t || t.title === name) return;
        await this.api.call('editForumTopic', { chat_id: this.cfg.chatId, message_thread_id: t.thread_id, name });
        this.db.prepare('UPDATE tg_topics SET title = ? WHERE chat_id = ?').run(name, chat.id);
      });
    }, this.cfg.renameDelayMs));
  }

  /** Waits for queued copies (tests, shutdown). */
  async idle () {
    while (this.queues.size) await Promise.all([...this.queues.values()]);
  }
}
