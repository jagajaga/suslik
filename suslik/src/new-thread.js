// SPDX-License-Identifier: AGPL-3.0-only

// "Make it a new thread": a chat, or one part of it, continues in a new chat.
//
// Two ways in, one path here:
//   - the bot, in any chat (the owner says "make it a new thread", "move the hotel part to a new chat"): the suslik-cards
//     plugin's `suslik_new_chat` tool posts to the bot listener with the session key OpenClaw gave the tool call, so the
//     bot can only act on the chat it is talking in, for that chat's account. The bot understands the request; nothing
//     here matches phrases.
//   - the apps: "Continue in new chat" on a message (POST /api/v1/chats/:id/continue with fromMessageId): the digest
//     covers that message and what follows it.
//
// What happens:
//   1. a digest of the source chat (chat-merge.js CONTINUE_SYSTEM, the cheap naming model; without it the owner's own
//      first and last questions): a name, what it is about, what was decided, what is open, its files. With a `part`
//      ("the Golvik hotel"), only that part.
//   2. a new chat in the same folders as the source, named by the bot or the digest, whose first (bot) message is the
//      digest with a suslik://chat link back; the same digest goes to the bot as a hidden preface of the owner's first
//      message there (as for chats made from meetings or other chats), so the bot has it as context.
//   3. the source chat gets a line "→ Continued in <name>" linking to the new chat.
//   4. automations: enabled OpenClaw automations bound to the source chat's session are listed in the answer, never
//      moved here. moveAutomations() moves the movable ones when the owner says yes (the app asks with a dialog; the
//      bot asks him, and the bot listener refuses until he has written in the chat since the new chat was made).
import { Budget, AiError } from './ai.js';
import { claudeMessages, hasClaude } from './claude.js';
import { displayTitle } from './chat-look.js';
import { tokenCost } from './naming.js';
import { CONTINUE_SYSTEM, CONTINUE_SCHEMA, CONTINUE_INPUT_CHARS, digestInput, parseContinueDigest, cleanTitle, buildContinueContext, continuedInLine } from './chat-merge.js';
import { boundJobs, listCronJobs } from './automations.js';

export const CONTINUE_TABLE = `
CREATE TABLE IF NOT EXISTS chat_continues (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  source_chat_id INTEGER NOT NULL,
  chat_id INTEGER NOT NULL,                   -- the new chat
  client_key TEXT NOT NULL DEFAULT '',        -- one per tap / tool call: the same key again returns this chat
  from_message_id INTEGER NOT NULL DEFAULT 0, -- "Continue in new chat" on this message (0: the whole chat)
  part TEXT NOT NULL DEFAULT '',              -- the part the bot was asked to move ('' = all)
  via TEXT NOT NULL DEFAULT 'app',            -- app | bot
  moved TEXT NOT NULL DEFAULT '[]',           -- JSON [{id, name}]: automations moved to the new chat
  source_last_id INTEGER NOT NULL DEFAULT 0,  -- the source's last message then (its "→ Continued in" line)
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_continues_key ON chat_continues (user_id, client_key);
CREATE INDEX IF NOT EXISTS chat_continues_source ON chat_continues (source_chat_id);
`;

/** Newest messages of the source chat the digest may read from. */
export const SOURCE_MESSAGES_MAX = 400;

const nowSec = () => Math.floor(Date.now() / 1000);
const oneLine = (s, n) => {
  const t = String(s || '').replace(/\s+/g, ' ').trim();
  return t.length > n ? `${t.slice(0, n - 1)}…` : t;
};

export class NewThreadError extends Error {
  constructor (status, message, extra = {}) { super(message); this.status = status; this.body = extra; }
}

export class NewThread {
  /**
   * @param folders  Folders (the new chat goes into the source chat's folders); optional
   * @param namer    Namer (naming.js): its model chain (Claude, then the OpenAI fallback) writes the digest
   * @param ask      (system, text, schema, {maxTokens, purpose, userId}) => model text; injectable for tests
   */
  constructor ({ store, bridge, folders = null, namer = null, config = null, fetch: fetchImpl = globalThis.fetch, log = () => {}, ask = null }) {
    this.store = store;
    this.db = store.db;
    this.bridge = bridge;
    this.folders = folders;
    this.log = log;
    this.fetch = fetchImpl;
    this.ai = config?.ai || {};
    this.db.exec(CONTINUE_TABLE);
    this.budget = new Budget(this.db, 'newthread', Number(config?.newThread?.perDay ?? 60));
    // Through the namer when there is one: the owner's Claude, else the OpenAI fallback, like chat names.
    const viaNamer = namer && ((system, text, schema, { maxTokens, userId }) => namer.name(text, '-', { system, schema, parse: (raw) => raw, tag: 'data', maxTokens, userId }));
    this.ask = ask || viaNamer || ((system, text, schema, opts) => this.askModel(system, text, schema, opts));
    this.canAsk = !!ask || !!namer?.enabled || hasClaude(this.ai, 1);
    this.inFlight = new Map();
  }

  /** The source chat of a bot tool call: the app chat whose OpenClaw session is `sessionKey`. */
  chatForSession (sessionKey) {
    const key = String(sessionKey || '');
    const chat = key && !key.startsWith('draft:') ? this.store.chatByKey(key) : null;
    if (!chat || chat.deleted) throw new NewThreadError(404, 'This conversation is not a Suslik chat, so it cannot be continued in a new chat from here.');
    return chat;
  }

  requireChat (chatId, userId) {
    const chat = this.store.chatById(Number(chatId));
    if (!chat || chat.deleted || chat.user_id !== userId) throw new NewThreadError(404, 'Chat not found');
    return chat;
  }

  /**
   * Continue `sourceId` in a new chat. → { chat, sourceChatId, continueId, automations: [{id, name, movable}], reused? }.
   * `fromMessageId`: start at that message (apps); `part`: only this part (the bot); `title`: the bot's name for it.
   */
  async start (userId, sourceId, { fromMessageId = 0, part = '', title = '', lang = 'en', clientKey = '', via = 'app' } = {}) {
    const source = this.requireChat(sourceId, userId);
    const ck = String(clientKey || '').slice(0, 80);
    if (ck) {
      const prior = this.db.prepare('SELECT * FROM chat_continues WHERE user_id = ? AND client_key = ?').get(userId, ck);
      const chat = prior && this.store.chatById(prior.chat_id);
      if (chat && !chat.deleted) return { ...(await this.result(prior, source)), reused: true };
    }
    const flight = `${userId}:${ck || `${source.id}:${fromMessageId}:${part}`}`;
    const running = this.inFlight.get(flight);
    if (running) return running;
    const p = this.startOnce(userId, source, { fromMessageId: Number(fromMessageId) || 0, part: oneLine(part, 160), title, lang: lang === 'ru' ? 'ru' : 'en', clientKey: ck, via })
      .finally(() => this.inFlight.delete(flight));
    this.inFlight.set(flight, p);
    return p;
  }

  async startOnce (userId, source, { fromMessageId, part, title, lang, clientKey, via }) {
    let messages = this.store.messagesBefore(source.id, 0, SOURCE_MESSAGES_MAX);
    if (fromMessageId) {
      const at = messages.findIndex((m) => m.id === fromMessageId);
      if (at < 0) {
        const m = this.store.db.prepare('SELECT id FROM messages WHERE chat_id = ? AND id = ? AND hidden = 0').get(source.id, fromMessageId);
        if (!m) throw new NewThreadError(404, 'Message not found');
        messages = this.store.db.prepare('SELECT * FROM messages WHERE chat_id = ? AND id >= ? AND hidden = 0 ORDER BY id LIMIT ?').all(source.id, fromMessageId, SOURCE_MESSAGES_MAX);
      } else {
        messages = messages.slice(at);
      }
    }
    // Bot replies still being written are not part of what moves.
    messages = messages.filter((m) => !m.streaming && (String(m.text || '').trim() !== '' || (m.attachments || '[]') !== '[]'));
    if (!messages.length) throw new NewThreadError(409, 'There is nothing in this chat to continue yet.');

    const sourceTitle = displayTitle(source);
    const digest = await this.digest(userId, sourceTitle, messages, part);
    const name = cleanTitle(title) || digest?.title || cleanTitle(part, 40) || sourceTitle;
    // Asked of the bot, the newest owner message is the request itself: not part of what moves (the model is told
    // to leave it out; the plain digest and the file list leave it out here).
    const last = messages[messages.length - 1];
    const covered = via === 'bot' && messages.length > 1 && last.role === 'user' ? messages.slice(0, -1) : messages;
    const ctx = buildContinueContext({ source: { id: source.id, title: sourceTitle }, messages: covered, digest, part, lang });

    const view = await this.bridge.createChat(name, userId);
    let chat = this.store.updateChat(view.id, { title_locked: 1, source_chat_ids: JSON.stringify([source.id]), meeting_context: ctx.prompt });
    const seed = this.store.addMessage(chat.id, { role: 'assistant', text: ctx.message });
    chat = this.store.updateChat(chat.id, { last_read_id: seed.id, updated_at: nowSec() });
    this.copyFolders(userId, source.id, chat.id);

    // The source chat's pointer to the new one (a line of its own; the bot's answer in that chat comes after it).
    const line = this.store.addMessage(source.id, { role: 'assistant', text: continuedInLine({ id: chat.id, title: displayTitle(chat) }, lang) });
    const src = this.store.updateChat(source.id, { updated_at: nowSec() });
    this.bridge.emitMessage(line);

    const r = this.db.prepare('INSERT INTO chat_continues (user_id, source_chat_id, chat_id, client_key, from_message_id, part, via, source_last_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)')
      .run(userId, source.id, chat.id, clientKey, fromMessageId, part, via, line.id, nowSec());
    this.bridge.emitChat(this.store.chatById(chat.id));
    this.bridge.emitChat(src);
    this.log(`new-thread: user ${userId} continued chat ${source.id} in ${chat.id} via ${via}${fromMessageId ? ` from message ${fromMessageId}` : ''}${part ? ' (a part)' : ''}${digest ? '' : ' (plain digest)'}`);
    return this.result(this.db.prepare('SELECT * FROM chat_continues WHERE id = ?').get(r.lastInsertRowid), source);
  }

  async result (row, source) {
    let automations = [];
    try {
      automations = boundJobs(await listCronJobs(this.bridge.oc), source.session_key);
    } catch (e) {
      this.log(`new-thread: cron.list: ${e.message}`);
    }
    const moved = new Set(JSON.parse(row.moved || '[]').map((m) => m.id));
    return {
      chat: this.bridge.chatView(this.store.chatById(row.chat_id)),
      sourceChatId: row.source_chat_id,
      continueId: row.id,
      automations: automations.filter((j) => !moved.has(j.id)),
    };
  }

  /** The new chat joins every folder the source chat is in. */
  copyFolders (userId, sourceId, chatId) {
    if (!this.folders) return;
    const ids = this.db.prepare(`SELECT cf.folder_id AS id FROM chat_folders cf JOIN folders f ON f.id = cf.folder_id
      WHERE cf.chat_id = ? AND cf.removed = 0 AND f.deleted = 0 AND f.user_id = ?`).all(sourceId, userId).map((r) => r.id);
    for (const id of ids) {
      try { this.folders.addChat(userId, id, chatId, { emit: false }); } catch (e) { this.log(`new-thread: folder ${id}: ${e.message}`); }
    }
    if (ids.length) this.folders.emit(userId);
  }

  /** The digest by the cheap model, or null (then the owner's own first and last questions stand in). */
  async digest (userId, title, messages, part) {
    const input = digestInput(messages, CONTINUE_INPUT_CHARS);
    if (!input || !this.canAsk || !this.budget.take()) return null;
    try {
      const text = `Chat "${title}"${part ? `\nPART: ${part}` : ''}\n${input}`;
      return parseContinueDigest(await this.ask(CONTINUE_SYSTEM, text, CONTINUE_SCHEMA, { maxTokens: 900, purpose: 'continue', userId }));
    } catch (e) {
      this.log(`new-thread digest: ${e.message}`);
      return null;
    }
  }

  /**
   * Move automations bound to the source chat's session to the new chat's (only those the owner said yes to, only
   * movable ones still bound there). `afterOwner`: refuse unless the owner wrote in the source chat after the new chat
   * was made (the bot listener: the bot must have asked him). → { moved: [{id, name}], automations: what is left }.
   */
  async moveAutomations (userId, sourceId, chatId, jobIds, { afterOwner = false } = {}) {
    const source = this.requireChat(sourceId, userId);
    const row = this.db.prepare('SELECT * FROM chat_continues WHERE user_id = ? AND source_chat_id = ? AND chat_id = ? ORDER BY id DESC LIMIT 1').get(userId, source.id, Number(chatId));
    if (!row) throw new NewThreadError(404, 'That chat was not continued from this one');
    let chat = this.store.chatById(row.chat_id);
    if (!chat || chat.deleted) throw new NewThreadError(404, 'The new chat is gone');
    const want = [...new Set((Array.isArray(jobIds) ? jobIds : []).map(String))].filter(Boolean);
    if (!want.length) throw new NewThreadError(400, 'jobIds required');
    if (afterOwner) {
      const said = this.db.prepare("SELECT 1 FROM messages WHERE chat_id = ? AND role = 'user' AND id > ? AND hidden = 0 LIMIT 1").get(source.id, row.source_last_id);
      if (!said) throw new NewThreadError(409, 'Ask the owner first: automations move only when he says so in this chat.');
    }
    if (!this.bridge.connected) throw new NewThreadError(503, 'The bot is not reachable right now, so its automations cannot be moved. Try again in a minute.');
    const bound = boundJobs(await listCronJobs(this.bridge.oc), source.session_key);
    const pick = bound.filter((j) => want.includes(j.id));
    const fixed = pick.filter((j) => !j.movable);
    if (fixed.length) throw new NewThreadError(409, `Automation “${fixed[0].name}” reports to this chat in a way that can’t be moved.`);
    if (pick.length < want.length) throw new NewThreadError(409, 'That automation is not bound to this chat (any more).');
    // The new chat needs its session (and, with the Telegram mirror, its topic) to be a target.
    chat = await this.bridge.ensureSession(chat, null, displayTitle(chat));
    const done = [];
    try {
      for (const j of pick) {
        await this.bridge.oc.request('cron.update', { id: j.id, patch: { sessionTarget: `session:${chat.session_key}` } });
        done.push({ id: j.id, name: j.name });
      }
    } catch (e) {
      for (const j of done) {
        await this.bridge.oc.request('cron.update', { id: j.id, patch: { sessionTarget: `session:${source.session_key}` } }).catch((x) => this.log(`new-thread: moving ${j.id} back: ${x.message}`));
      }
      throw new NewThreadError(502, `The automations could not be moved (${e.message}); they still report to this chat.`);
    }
    const moved = [...JSON.parse(row.moved || '[]'), ...done];
    this.db.prepare('UPDATE chat_continues SET moved = ? WHERE id = ?').run(JSON.stringify(moved), row.id);
    this.log(`new-thread: user ${userId} moved ${done.length} automation(s) from chat ${source.id} to ${chat.id}`);
    const left = boundJobs(await listCronJobs(this.bridge.oc).catch(() => []), source.session_key);
    return { moved: done, chat: this.bridge.chatView(this.store.chatById(chat.id)), automations: left };
  }

  async askModel (system, text, schema, { maxTokens = 900, purpose = 'continue', userId } = {}) {
    const model = this.ai.namingModel;
    const r = await claudeMessages(this.fetch, this.ai, {
      model,
      max_tokens: maxTokens,
      system,
      output_config: { format: { type: 'json_schema', schema } },
      messages: [{ role: 'user', content: `<data>\n${text}\n</data>` }],
    }, { timeoutMs: 90_000, log: this.log, label: `new-thread ${purpose}`, userId });
    const cost = tokenCost(model, r.usage?.input_tokens ?? 0, r.usage?.output_tokens ?? 0);
    this.budget.addCost(cost);
    this.log(`new-thread ${purpose} model=${model} in=${r.usage?.input_tokens ?? 0} out=${r.usage?.output_tokens ?? 0} cost≈$${cost.toFixed(5)} via=${r.via}`);
    if (r.stop_reason === 'max_tokens') throw new AiError('answer cut off at max_tokens');
    return (r.content || []).filter((b) => b.type === 'text').map((b) => b.text).join('');
  }
}
