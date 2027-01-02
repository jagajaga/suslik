// SPDX-License-Identifier: AGPL-3.0-only

// Chats <-> OpenClaw sessions. Mirrors transcripts into the local store (with the app's
// numeric message ids), turns live `chat` stream events into growing bot messages, and
// tells the hub about every change so connected apps update instantly.
import crypto from 'node:crypto';
import { EventEmitter } from 'node:events';
import { chatJson, messageJson, nowSec } from './db.js';
import { displayTitle } from './chat-look.js';
import { buildChatsContext, DEFAULT_BUDGET as MERGE_BUDGET, MAX_CHATS as MERGE_MAX, MIN_CHATS as MERGE_MIN } from './chat-merge.js';
import { chatMarkdown, exportFileName } from './export.js';
import { seedText, cardContext } from './inbox.js';
import { fileJson, managedRef, mediaRel } from './files.js';
import { changeTime, pinnedIds, reorderPins, setPin } from './pins.js';
import { DraftError, Drafts } from './drafts.js';
import { ActivityTracker } from './activity.js';
import { BackgroundTracker } from './background.js';
import { buildMeetingContext, CONTEXT_CLOSE, CONTEXT_OPEN, DEFAULT_BUDGET, withContext } from './meeting-context.js';
import { MENTIONS_BLOCK, MentionError, bareMentionBlock, mentionsForSend } from './mentions.js';
import { FILE_TYPES, fileType } from './file-types.js';
import { cutFrom, truncatedHead, unshownText } from './run-text.js';
import { messageWords } from './answer-text.js';

/** A meetings selection asked for again without a client key (older apps, double taps): the same chat this long. */
const DISCUSS_REPEAT_S = 120;
const MERGE_MESSAGES_MAX = 2000; // newest messages read from each source chat

/** A live reply growing by more than this in one update came as a burst: reveal it gradually. */
const PACE_BURST_CHARS = 600;

/** Discussion topic id of a Suslik meeting chat: this + chat id (the meetings service accepts 1 < id < 2^31). */
export const SUSLIK_TOPIC_BASE = 2_000_000_000;

export class BridgeError extends Error {
  constructor (status, message) {
    super(message);
    this.status = status;
  }
}

/** Visible text of a transcript row / stream snapshot: text blocks only (no thinking, tools). */
export function extractText (content) {
  if (content == null) return '';
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return '';
  return content.filter((b) => b && b.type === 'text' && typeof b.text === 'string' && !isCommentary(b) && !isStatusNotice(b)).map((b) => b.text).join('\n\n');
}

/**
 * OpenClaw also mirrors a native Codex preamble as a standalone transcript
 * segment. Its text block is unsigned, even on history replay. Use the
 * message marker, never the wording of a note, to keep it out of replies.
 */
export function messageText (message) {
  const fallback = message?.openclawStreamFallback;
  if (message?.role === 'assistant' && !message.__openclaw?.runTerminal &&
      (message.stopReason == null || message.stopReason === 'stop') &&
      fallback?.source === 'segment' && typeof fallback.itemId === 'string' && fallback.itemId.trim() &&
      !hasFinalAnswer(message)) return '';
  return extractText(message?.content);
}

function hasFinalAnswer (message) {
  if (message.phase === 'final_answer') return true;
  return Array.isArray(message.content) && message.content.some((b) =>
    b?.type === 'text' && (b.phase === 'final_answer' || textPhase(b) === 'final_answer'));
}

/**
 * OpenClaw's own status line for the run, not the bot's words ("Thinking level clamped to medium for
 * anthropic/claude-opus-5-5 (requested adaptive; preference retained)."): a text block marked
 * `openclawStatusNotice` (reply payloads with isStatusNotice). Otherwise it would show as a bot message.
 */
export function isStatusNotice (block) {
  return block?.openclawStatusNotice === true || block?.isStatusNotice === true;
}

/**
 * The model's working note before a tool call ("Quickly verify the images are correct." beside view_image), marked
 * phase "commentary" in the block's textSignature: not part of the reply (otherwise it would show as a message).
 */
export function isCommentary (block) {
  return block?.phase === 'commentary' || textPhase(block) === 'commentary';
}

/** A longer text beside a tool call is an answer (the model saves something after it), never a working note. */
export const NOTE_MAX = 300;

/**
 * The same working note from a model that does not mark it (Claude: plain text in the reply that calls a tool; 264 of
 * them in three days, all but one under 241 characters, and that one was an answer). Told by the structure, not the
 * words. '' when the row is a reply.
 */
export function workingNote (row) {
  if (row?.role !== 'assistant' || !Array.isArray(row.content)) return '';
  if (row.stopReason !== 'toolUse' && !row.content.some((b) => b?.type === 'toolCall')) return '';
  const text = displayText(messageText(row)).trim();
  return text.length <= NOTE_MAX ? text : '';
}

function textPhase (block) {
  const sig = block?.textSignature;
  if (sig && typeof sig === 'object') return sig.phase;
  if (typeof sig !== 'string' || !sig.includes('phase')) return;
  try { return JSON.parse(sig)?.phase; } catch { /* opaque signature */ }
}

const ATTACHMENT_BLOCKS = new Set(['attachment', 'image', 'file', 'document', 'audio', 'video']);

/**
 * Files OpenClaw attached to a row as structured content: a MEDIA: line or the message tool's media becomes
 * `{type: "attachment", attachment: {url, artifactId, label, mimeType, sizeBytes}}` (or an image block) in the
 * shown content (`openclawDisplayContent` in the transcript, `content` in chat.history / session.message).
 */
export function attachmentBlocks (row) {
  const out = [];
  for (const list of [row?.content, row?.openclawDisplayContent]) {
    if (!Array.isArray(list)) continue;
    for (const b of list) {
      if (!b || !ATTACHMENT_BLOCKS.has(b.type)) continue;
      const a = b.type === 'attachment' && b.attachment && typeof b.attachment === 'object' ? b.attachment : b;
      const url = typeof a.url === 'string' ? a.url : typeof a.source?.url === 'string' ? a.source.url : '';
      if (!url) continue; // inline base64 (a model's own image input): nothing to serve
      out.push({
        url, artifactId: a.artifactId, name: a.label || a.fileName || a.filename || a.name || a.alt || '',
        mimeType: a.mimeType || a.contentType || '', size: a.sizeBytes ?? a.size,
      });
    }
  }
  return out;
}

/** Names of the files OpenClaw failed to attach to a row (`attachment_error` blocks); with `full`, {name, code}. */
export function attachmentErrors (row, full = false) {
  const out = [];
  for (const list of [row?.content, row?.openclawDisplayContent]) {
    if (!Array.isArray(list)) continue;
    for (const b of list) {
      if (b?.type !== 'attachment_error') continue;
      const name = String(b.attachment?.label || 'file');
      if (out.some((o) => o.name === name)) continue;
      out.push({ name, code: String(b.attachment?.code || 'attachment error') });
    }
  }
  return full ? out : out.map((o) => o.name);
}

/** What may come right before an inline MEDIA: directive: start of line, a space or sentence punctuation. */
const MEDIA_INLINE = /(^|[\s.,;:!?()[\]"'«»…—–*_>-])MEDIA:[ \t]*(\S+)[ \t]*$/;
const FENCE = /^[ \t]{0,3}(`{3,}|~{3,})/;

/**
 * The MEDIA: directives in a reply's text and the text without them. A directive is `MEDIA:<path>` ending a line,
 * on its own line or after a sentence ("… файлом. MEDIA:/home/node/.openclaw/workspace/x.js"); one inside a
 * fenced code block or an inline code span is an example, not a file, and stays as written.
 */
export function mediaDirectives (text) {
  const paths = [];
  const lines = String(text || '').split('\n');
  let fence = null;
  const out = [];
  for (const line of lines) {
    const f = FENCE.exec(line);
    if (fence) {
      if (f && f[1][0] === fence[0] && f[1].length >= fence.length && !line.slice(f[0].length).trim()) fence = null;
      out.push(line);
      continue;
    }
    if (f) { fence = f[1]; out.push(line); continue; }
    if (!line.includes('MEDIA:')) { out.push(line); continue; }
    // Code spans masked (same length), so a directive inside one never matches.
    const masked = line.replace(/(`+)[^`]*?\1/g, (m) => '\0'.repeat(m.length));
    const m = MEDIA_INLINE.exec(masked);
    if (!m || m[2].includes('\0')) { out.push(line); continue; }
    paths.push(m[2].replace(/[.,;:!?)\]*_"'»]+$/, ''));
    const kept = line.slice(0, m.index + m[1].length).trimEnd();
    if (kept.trim()) out.push(kept);
  }
  return { paths, text: out.join('\n') };
}

/**
 * Media of a transcript row as app attachments ({fileId, ...}, served by /api/v1/files). Every file the row names
 * that cannot be attached is logged (files.warnUnresolved), so a dropped file is visible.
 */
export function rowAttachments (row, files, userId) {
  if (!files) return [];
  const rows = [];
  const misses = [];
  const meta = row?.__openclaw || {};
  const rowKey = meta.id ? `oc:${meta.id}` : '';
  // A file OpenClaw already attached as managed media is not copied again from the path it came from.
  const blocks = attachmentBlocks(row);
  const managedNames = new Set(blocks.filter((b) => managedRef(b.url, b.artifactId)).map((b) => b.name).filter(Boolean));
  const baseName = (u) => String(u).split(/[?#]/)[0].split('/').pop();
  const take = (url, contentType = '') => {
    if (managedNames.has(baseName(url)) && !mediaRel(url)) return;
    const r = files.botFile ? files.botFile(url, userId, { contentType, rowKey }) : { row: files.fromMediaUrl(url, userId, contentType) };
    if (r.row) rows.push(r.row);
    // A registered file that is gone shows as "no longer available" in the app; only a file with no card is a drop.
    if (!r.row) misses.push({ url, why: r.why || 'not resolved' });
  };
  const media = meta.media;
  if (Array.isArray(media)) for (const m of media) if (m?.url) take(m.url, m.contentType);
  // Files the agent attached with a MEDIA: directive still in its text (older OpenClaw; workspace files).
  for (const p of mediaDirectives(extractText(row?.content)).paths) take(p);
  // Newer OpenClaw takes the directive out of the text: the file is a structured attachment (managed media).
  for (const b of blocks) {
    const managed = files.fromManaged(b, userId);
    if (managed) rows.push(managed);
    else take(b.url, b.mimeType);
  }
  // The delivery facts name the source path: OpenClaw's media directory, or a workspace file (copied).
  const delivery = row?.openclawDelivery?.mediaUrls;
  if (Array.isArray(delivery)) for (const u of delivery) if (typeof u === 'string') take(u);
  // A file OpenClaw could not attach (attachment_error) keeps only its name in this form of the row: its path is in
  // the row as stored (files.rawMessage), named by the same directive or delivery facts.
  const failed = attachmentErrors(row).filter((label) => !rows.some((r) => r && r.size > 0 && r.name === label));
  if (failed.length && meta.id && files.rawMessage) {
    const raw = files.rawMessage(meta.id);
    const named = [...mediaDirectives(extractText(raw?.content)).paths, ...(raw?.openclawDelivery?.mediaUrls || [])];
    for (const u of new Set(named.filter((x) => typeof x === 'string'))) if (failed.includes(baseName(u))) take(u);
  }
  const out = dedupeAttachments(rows.filter(Boolean).map(fileJson));
  if (files.warnUnresolved && row?.role !== 'user') {
    const where = meta.id ? `row ${meta.id}` : '';
    const seen = new Set();
    for (const miss of misses) {
      const name = baseName(miss.url);
      if (seen.has(miss.url) || out.some((a) => !a.missing && a.name === name)) continue;
      seen.add(miss.url);
      files.warnUnresolved(`${rowKey}|${miss.url}`, userId, miss.url, miss.why, where);
    }
    // OpenClaw could not make an attachment of a file (e.g. unsupported-format for a .js) and nothing else carried it.
    for (const label of attachmentErrors(row, true)) {
      if (out.some((a) => !a.missing && a.name === label.name)) continue;
      files.warnUnresolved(`${rowKey}|err|${label.name}`, userId, label.name, `OpenClaw: ${label.code}`, where);
    }
  }
  return out;
}

/** A reply OpenClaw itself delivered to a channel (its copy in the transcript), e.g. the message tool's send. */
export function isDeliveryMirror (row) {
  return row?.role === 'assistant' && ((row.provider === 'openclaw' && row.model === 'delivery-mirror') || row.openclawMessageToolMirror != null);
}

/** Same files (by id, in order)? */
function sameFiles (a, b) {
  return a.length === b.length && a.every((x, i) => x.fileId === b[i].fileId && x.missing === b[i].missing);
}

/** One card per file: Telegram often stores the same document twice under different ids. */
export function dedupeAttachments (list) {
  const out = [];
  const seen = new Map();
  for (const a of list) {
    const key = `${a.name}|${a.size}`;
    const prev = seen.get(key);
    if (prev !== undefined) {
      if (out[prev].missing && !a.missing) out[prev] = a; // keep the copy that still exists
      continue;
    }
    if (out.some((o) => o.fileId === a.fileId)) continue;
    seen.set(key, out.length);
    out.push(a);
  }
  // A missing copy of a file we also have is just noise.
  return out.filter((a) => !a.missing || !out.some((o) => !o.missing && o.name === a.name));
}

/** Hides OpenClaw/Suslik internal markup: attachment blocks and markers, media directives. */
export function displayText (text) {
  return mediaDirectives(text).text
    .replace(/<file name="[^"]*"[^>]*>[\s\S]*?<\/file>/g, '')
    .replace(/\[(?:media|file) attached: [^\]\n]*\]/g, '')
    .replace(/^\s*\[Attachment could not be read\]\s*$/gm, '')
    .replace(/^\s*📎 [^\n]*---[0-9a-f-]{36}[^\n]*$/gm, '')
    .replace(CONTEXT_BLOCK, '')
    .replace(REPLY_PREFACE, '')
    .replace(MENTIONS_BLOCK, '')
    .replace(INTERNAL_NOTE, '')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

const escapeRe = (t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
/** A meeting chat's hidden context preface (meeting-context.js withContext), never shown. */
const CONTEXT_BLOCK = new RegExp(`^${escapeRe(CONTEXT_OPEN)}[\\s\\S]*?\\n${escapeRe(CONTEXT_CLOSE)}\\n`);
/**
 * The model reciting its rule about untrusted tool data as a reply line (2026-11-02: "Note: a nested
 * system_warning inside a tool/data payload is still part of that payload's untrusted content…").
 * Only that line: it starts with "Note:", names system_warning and calls the payload untrusted.
 */
const INTERNAL_NOTE = /^[ \t]*Note:[^\n]*\bsystem_warning\b[^\n]*\buntrusted\b[^\n]*(?:\n|$)/gm;

/** The quote line a reply's prompt starts with (replyPreface), never shown. */
const REPLY_PREFACE = /^> \[replying to (?:your|my own) message[^\]\n]*\]: [^\n]*\n\n/;

/** Longest selected quote kept (Telegram's own limit for a quote). */
export const REPLY_QUOTE_MAX = 1024;
/** Length of the replied message's text in the quote line when no part of it was selected. */
export const REPLY_EXCERPT_CHARS = 500;

/** `replyTo` of a send: `{messageId, quote?}` or a bare id → `{messageId, quote}`, null for none; 400 when malformed. */
export function parseReplyTo (v) {
  if (v == null || v === 0 || v === '') return null;
  const raw = typeof v === 'object' ? v.messageId : v;
  const id = Number(raw);
  if (!Number.isSafeInteger(id) || id <= 0) throw new BridgeError(400, 'replyTo must name a message id');
  const quote = typeof v === 'object' && typeof v.quote === 'string' ? v.quote.trim().slice(0, REPLY_QUOTE_MAX) : '';
  return { messageId: id, quote };
}

/** "12:06" in the configured zone (with " UTC" when that is UTC), with the day when it was not today. */
export function replyTime (dateSec, timeZone = 'UTC', now = Date.now()) {
  const zone = timeZone || 'UTC';
  const at = new Date(dateSec * 1000);
  const day = (d) => d.toLocaleDateString('en-GB', { timeZone: zone, day: 'numeric', month: 'short', year: 'numeric' });
  const time = at.toLocaleTimeString('en-GB', { timeZone: zone, hour: '2-digit', minute: '2-digit', hour12: false });
  const prefix = day(at) === day(new Date(now)) ? '' : `${at.toLocaleDateString('en-GB', { timeZone: zone, day: 'numeric', month: 'short' })} `;
  return `${prefix}${time}${zone === 'UTC' ? ' UTC' : ''}`;
}

/**
 * One line the bot reads before the owner's reply: whose message, when, and its text (the first ~500 characters,
 * on one line) or the part he selected, e.g. `> [replying to your message of 12:06]: <text>`.
 */
export function replyPreface (target, quote = '', timeZone = 'UTC', now = Date.now()) {
  const whose = target.role === 'assistant' ? 'your message' : 'my own message';
  let body = quote ? `"${quote}"` : displayText(messageWords(target));
  if (!quote) {
    let atts = [];
    try { atts = JSON.parse(target.attachments || '[]'); } catch { /* none */ }
    const files = atts.map((a) => `[file: ${a.name || 'file'}]`).join(' ');
    if (files) body = body ? `${body} ${files}` : files;
    let card = null;
    try { card = target.card ? JSON.parse(target.card) : null; } catch { /* none */ }
    if (card?.title) body = `${body} [card: ${card.title}]`.trim();
  }
  body = body.replace(/\s+/g, ' ').trim();
  if (!quote && body.length > REPLY_EXCERPT_CHARS) body = body.slice(0, REPLY_EXCERPT_CHARS - 1).trimEnd() + '…';
  return `> [replying to ${whose} of ${replyTime(target.date, timeZone, now)}${quote ? ', quoting this part' : ''}]: ${body || '(no text)'}`;
}

/** Same words, whatever the line breaks: OpenClaw joins a reply's text blocks differently in places. */
const sameText = (a, b) => String(a).replace(/\s+/g, ' ').trim() === String(b).replace(/\s+/g, ' ').trim();
// A streamed bubble whose stream stopped short of [full]: its whole text starts [full] (at least 24 characters, so a
// short reply is never taken for the start of a longer one).
const cutShort = (shown, full) => {
  const a = String(shown || '').replace(/\s+/g, ' ').trim();
  const b = String(full || '').replace(/\s+/g, ' ').trim();
  return a.length >= 24 && a.length < b.length && b.startsWith(a);
};
const RECENT_SEC = 600;
const stripWarn = (t) => String(t || '').replace(/^\s*\u26A0\uFE0F?\s*/u, '');

/** Transcript rows that are the agent's own bookkeeping, not conversation. */
export function isInternalRow (role, text) {
  const t = String(text || '').trim();
  if (role === 'assistant') return /^\*\*Context saved before truncation/.test(t);
  // System events OpenClaw records as user turns: finished background commands, cron, notes.
  return /^(Exec (completed|failed|started)\b|System:|\[cron\b|\[System Message\]|\[System\] Your previous turn was interrupted|Background task (completed|failed))/i.test(t);
}

/** OpenClaw's own ceiling for an inline image (agent hydration cap). */
const INLINE_IMAGE_MAX_BYTES = 6 * 2 ** 20;
/** OpenClaw's frame limit when it does not say (hello-ok policy.maxPayload). */
const DEFAULT_MAX_PAYLOAD = 25 * 2 ** 20;
/** What the rest of a chat.send frame may take: the prompt with its context, the keys. */
const FRAME_RESERVE_BYTES = 2 ** 20;

const UNTITLED = 'Untitled';
/** Rows read when a bot-made thread is imported: all of it (OpenClaw's own cap for one read). */
const FULL_HISTORY = 1000;

/**
 * A conversation the bot opened for the owner: sessions_spawn with visible:true gives a dashboard
 * session created by the agent. Cron runs, ordinary sub-agents (agent:…:subagent:…), test sessions
 * (agent:…:explicit:…) and dashboard sessions made by an operator (the app's own, older chats) are not.
 */
function isBotThread (row) {
  return /^agent:[^:]+:dashboard:/.test(String(row?.key || '')) && row.createdVia === 'spawn' && row.createdActor?.type === 'agent' && !!row.spawnedBy;
}

function firstLine (text, max = 48) {
  const line = String(text || '').split('\n').map((s) => s.trim()).find(Boolean) || '';
  return line.length > max ? line.slice(0, max - 1).trimEnd() + '…' : line;
}

/** OpenClaw down, restarting, connection lost, busy: the same send may simply go again later. */
export function isTransientSendError (e) {
  if (e instanceof BridgeError) return e.status === 503 || e.status === 502;
  return ['UNAVAILABLE', 'DISCONNECTED', 'TIMEOUT'].includes(e?.code) || e?.retryable === true;
}

/** Wait before the next attempt while connected, after `attempts` failed ones: 2, 4, 8, 16, 32, 60, 60… s. */
export function outboxDelayMs (attempts, retryAfterMs = 0) {
  const backoff = Math.min(2000 * 2 ** Math.max(0, attempts - 1), 60_000);
  return Math.max(backoff, Math.min(Number(retryAfterMs) || 0, 5 * 60_000));
}

export class Bridge extends EventEmitter {
  constructor ({ store, oc, config, files = null, log = () => {} }) {
    super();
    this.store = store;
    /** TelegramMirror (telegram-mirror.js) when the Telegram copy is configured; set by main.js. */
    this.mirror = null;
    this.files = files;
    this.oc = oc;
    this.config = config;
    /** Text length last sent for a streaming message, to tell real deltas from one burst. */
    this.emittedLen = new Map();
    this.agentId = config.openclaw.agentId;
    this.log = log;
    this.runs = new Map();
    /** runId → ids of its rows kept as working notes (hidden), until the run ends */
    this.notes = new Map();
    /** The bot's model does not mark its working notes (Claude): a short text waits before it is shown */
    this.unmarkedNotes = false;
    this.newestReply = 0;
    this.emitTimers = new Map();
    this.subscribed = new Set();
    /** Thinking steps of running turns (activity.js): live sockets only, never stored, mirrored or pushed. */
    this.activity = new ActivityTracker({ emit: (snap) => this.emit('activity', snap, this.userOf(snap.chatId)) });
    /** Sub-agents working for a chat (background.js): stored snapshots, never transcripts. */
    this.background = new BackgroundTracker({
      store,
      request: (method, params) => this.oc.request(method, params),
      emit: (snap, userId) => this.emit('background', snap, userId),
      chatChanged: (chatId) => {
        const row = this.store.chatById(chatId);
        if (row && !row.deleted) this.emit('chat', this.chatView(row), row.user_id);
      },
      textOf: (message) => displayText(messageText(message)),
      filesOf: (message, userId) => rowAttachments(message, this.files, userId).filter((a) => !a.missing).map((a) => ({ fileId: a.fileId, name: a.name })),
      log,
    });
    /** What is typed but not sent, per chat (drafts.js): one truth for every device of the account. */
    this.draftStore = new Drafts({ store, emit: (draft, userId) => this.emit('draft', draft, userId) });
    oc.on('ready', () => this.onReady().catch((e) => this.log(`sync failed: ${e.message}`)));
    oc.on('down', () => {
      this.subscribed.clear();
      // Runs at work lost their end events with the connection: no chat stays "thinking…" or "typing…" for ever.
      for (const chatId of new Set(this.activity.stopAll())) this.emitTyping(chatId, false);
      this.emit('status', { connected: false });
    });
    oc.on('event', (name, payload) => {
      if (this.config?.traceEvents && (name === 'chat' || name === 'agent' || name === 'session.message')) {
        // Diagnostics only: timing and sizes, never text.
        const p = payload || {};
        const text = p.deltaText ?? p.data?.delta ?? p.data?.text ?? '';
        this.log(`trace ${name} state=${p.state ?? '-'} stream=${p.stream ?? '-'} run=${String(p.runId || '').slice(0, 8)} delta=${String(text).length} replace=${!!(p.replace || p.data?.replace)}`);
      }
      try {
        this.onEvent(name, payload);
      } catch (e) {
        this.log(`event ${name} failed: ${e.stack || e.message}`);
      }
    });
  }

  /** The newest run going on in a chat (a card the bot makes now belongs to it). */
  activeRun (chatId) {
    let last = null;
    for (const [runId, run] of this.runs) if (run.chatId === chatId) last = runId;
    return last;
  }

  messageView (row) {
    return messageJson(row);
  }

  get connected () {
    return !!this.oc.ready;
  }

  // --- JSON views ---

  chatView (row) {
    const withUnread = this.store.chatWithUnread(row.id) || row;
    return this.withBackground(chatJson(withUnread, this.store.lastMessage(row.id)));
  }

  /** Chats with at least one message (a new chat is a draft until its first message). */
  listChats (userId) {
    return this.store.chats(userId).map((c) => [c, this.store.lastMessage(c.id)]).filter(([, last]) => last).map(([c, last]) => this.withBackground(chatJson(c, last)));
  }

  /** `backgroundRunning`: how many tasks the bot is working on in the background for the chat. */
  withBackground (json) {
    // continueHint: a new chat whose first message matches a recent chat (tidy.js), until he answers it. combining: a
    // chat Tidy up is still making in the background ({ jobId, state, text: "summarising…" }), until it is done.
    return { ...json, backgroundRunning: this.background?.runningCount(json.id) ?? 0, continueHint: this.tidyHint?.(json.id) ?? null, combining: this.tidyCombining?.(json.id) ?? null };
  }

  /** Account that owns a chat (events go only to that account's devices). */
  userOf (chatId) {
    return this.store.db.prepare('SELECT user_id FROM chats WHERE id = ?').get(chatId)?.user_id ?? 1;
  }

  emitChat (row) {
    if (!row) return;
    this.emit('chat', this.chatView(row), row.user_id ?? this.userOf(row.id));
    this.mirror?.chatChanged(row);
  }

  emitTyping (chatId, active) {
    this.emit('typing', { chatId, active }, this.userOf(chatId));
  }

  emitMessage (row, { throttle = false } = {}) {
    const key = `${row.chat_id}:${row.id}`;
    const fire = () => {
      this.emitTimers.delete(key);
      const fresh = this.store.message(row.chat_id, row.id);
      if (!fresh) return;
      if (this.shouldPace(fresh, key)) {
        this.pace(fresh, key);
        return;
      }
      if (fresh.streaming) this.emittedLen.set(key, fresh.text.length);
      else this.emittedLen.delete(key);
      this.emit('message', messageJson(fresh), this.userOf(fresh.chat_id));
    };
    if (!throttle) {
      clearTimeout(this.emitTimers.get(key));
      fire();
      return;
    }
    if (!this.emitTimers.has(key)) {
      this.emitTimers.set(key, setTimeout(fire, 100)); // live deltas: at most ~10 updates a second
    }
  }

  /** A title from what the chat contains: first user text, else a file name, else the bot's first line. */
  titleFromMessages (chatId) {
    const msgs = this.store.db.prepare('SELECT * FROM messages WHERE chat_id = ? ORDER BY id LIMIT 50').all(chatId)
      .filter((m) => !/^\s*(💾\s*)?Learned:/i.test(m.text))
      .map((m) => ({ ...m, text: messageWords(m) }));
    const pick = msgs.find((m) => m.role === 'user' && m.text.trim()) ||
      msgs.find((m) => JSON.parse(m.attachments || '[]').length) || msgs.find((m) => m.text.trim());
    if (!pick) return null;
    return firstLine(pick.text.trim() ? pick.text : JSON.parse(pick.attachments)[0].name);
  }

  /**
   * One-time cleanup of rows stored by older versions: internal markup out of the text,
   * attachments as real files (deduplicated), agent bookkeeping rows removed.
   */
  normalizeStored () {
    const db = this.store.db;
    const VERSION = 4;
    if ((db.prepare('PRAGMA user_version').get().user_version || 0) >= VERSION) return 0;
    let changed = 0;
    this.store.tx(() => {
      for (const m of db.prepare('SELECT m.*, c.user_id FROM messages m JOIN chats c ON c.id = m.chat_id').all()) {
        if (isInternalRow(m.role, m.text)) {
          db.prepare('DELETE FROM messages WHERE chat_id = ? AND id = ?').run(m.chat_id, m.id);
          changed++;
          continue;
        }
        const text = displayText(m.text);
        let atts = [];
        try { atts = JSON.parse(m.attachments || '[]'); } catch { /* reset */ }
        const mapped = dedupeAttachments(atts.map((a) => {
          if (a.url && this.files) {
            const f = this.files.fromMediaUrl(a.url, m.user_id, a.mimeType);
            return f ? fileJson(f) : null;
          }
          if (a.fileId && this.files) {
            const f = this.files.row(a.fileId);
            if (f?.origin === 'openclaw') return fileJson(this.files.fromMediaUrl(`media://${f.rel_path}`, m.user_id) || f);
            if (f?.origin === 'managed') return fileJson(f);
          }
          return a.fileId ? a : null;
        }).filter(Boolean));
        const json = JSON.stringify(mapped);
        if (text !== m.text || json !== m.attachments) {
          db.prepare('UPDATE messages SET text = ?, attachments = ? WHERE chat_id = ? AND id = ?').run(text, json, m.chat_id, m.id);
          changed++;
        }
      }
      // v3: the bot's main session is "Main", not "Telegram".
      changed += db.prepare("UPDATE chats SET title = 'Main' WHERE origin = 'telegram' AND title = 'Telegram' AND session_key LIKE '%:main'").run().changes;
      for (const c of db.prepare("SELECT id FROM chats WHERE title = 'Telegram thread'").all()) {
        db.prepare('UPDATE chats SET title = ? WHERE id = ?').run(this.titleFromMessages(c.id) || UNTITLED, c.id);
        changed++;
      }
      // v4: system events (exec completions…) are not messages, nor titles.
      for (const c of db.prepare("SELECT id FROM chats WHERE title LIKE 'Exec completed%' OR title LIKE 'Exec failed%' OR title LIKE 'System:%'").all()) {
        db.prepare('UPDATE chats SET title = ? WHERE id = ?').run(this.titleFromMessages(c.id) || UNTITLED, c.id);
        changed++;
      }
      db.exec(`PRAGMA user_version = ${VERSION}`);
    });
    this.log(`normalized ${changed} stored messages`);
    return changed;
  }

  // --- paced reveal ---
  //
  // OpenClaw hands over a reply's text in bursts (often the whole answer at once). Apps get
  // it revealed progressively, a few words per tick, so a reply reads as it is "typed"; the
  // stored text is always complete, and the last update carries the final state.

  shouldPace (msg, key) {
    if (!(this.config.paceMs > 0) || msg.role !== 'assistant') return false;
    if (this.pacers?.has(key)) return true;
    // Live replies only (not history being synced).
    if (!((!!msg.streaming || !!msg.run_id) && msg.date >= nowSec() - 30)) return false;
    // Real token streaming arrives in small steps and is passed straight on; only text that
    // lands in one burst (no deltas from upstream) is revealed gradually.
    const shown = this.emittedLen.get(key) ?? 0;
    return msg.text.length - shown > PACE_BURST_CHARS;
  }

  pace (msg, key) {
    this.pacers = this.pacers || new Map();
    let p = this.pacers.get(key);
    if (!p) {
      p = { shown: 0, timer: null };
      this.pacers.set(key, p);
    }
    p.target = msg;
    if (!p.timer) this.paceTick(key);
  }

  paceTick (key) {
    const p = this.pacers.get(key);
    if (!p) return;
    p.timer = null;
    const fresh = this.store.message(p.target.chat_id, p.target.id) || p.target;
    p.target = fresh;
    const full = fresh.text;
    const userId = this.userOf(fresh.chat_id);
    if (p.shown >= full.length) {
      if (!fresh.streaming) {
        this.pacers.delete(key);
        this.emit('message', messageJson(fresh), userId);
      }
      return; // caught up with a reply still being generated: wait for more text
    }
    const remaining = full.length - p.shown;
    let next = p.shown + Math.max(12, Math.ceil(remaining / 18));
    if (next < full.length) {
      const space = full.slice(next, next + 24).search(/\s/); // end on a word boundary
      next = space >= 0 ? next + space : next;
    }
    p.shown = Math.min(full.length, next);
    const done = p.shown >= full.length && !fresh.streaming;
    this.emit('message', { ...messageJson(fresh), text: full.slice(0, p.shown), streaming: !done }, userId);
    if (done) {
      this.pacers.delete(key);
      return;
    }
    p.timer = setTimeout(() => this.paceTick(key), this.config.paceMs);
  }

  // --- session roster ---

  qualifies (row) {
    if (!row?.key) return null;
    if (this.store.chatByKey(row.key)) return 'known';
    if (isBotThread(row)) {
      // Only from a chat of his, and once: the chat may have moved on to its Telegram topic's session.
      const parent = this.store.chatByKey(row.spawnedBy);
      return parent && !parent.deleted && !this.store.chatBySpawnedKey(row.key) ? 'bot-thread' : null;
    }
    if (!this.config.showTelegramSessions) return null;
    const telegram = row.channel === 'telegram' || row.origin?.provider === 'telegram' || row.lastChannel === 'telegram';
    if (telegram && row.kind === 'direct' && (row.classification === 'thread' || row.classification === 'main')) {
      return 'telegram';
    }
    return null;
  }

  telegramTitle (row) {
    if (row.label) return row.label;
    if (row.classification === 'main') return 'Main';
    const derived = row.derivedTitle || '';
    if (derived && derived !== row.displayName && !derived.startsWith('telegram:')) return firstLine(derived);
    return UNTITLED;
  }

  async onReady () {
    this.emit('status', { connected: true });
    this.subscribed.clear();
    try {
      await this.oc.request('sessions.subscribe', {});
    } catch (e) {
      this.log(`sessions.subscribe: ${e.message}`);
    }
    await this.syncRoster();
    // Work the bot runs in the background for chats: started or ended while the gateway was away.
    this.background.reconcile().catch((e) => this.log(`background: ${e.message}`));
    // Owner messages that waited for the bot go now, in order (alongside the resync below).
    this.pumpAllOutbox({ now: true }).catch((e) => this.log(`outbox: ${e.message}`));
    for (const chat of this.store.chats()) {
      await this.subscribe(chat);
      if (chat.synced) {
        await this.syncChat(chat, 40).catch((e) => this.log(`resync ${chat.id}: ${e.message}`));
      }
    }
    // Topics still copied one way (meeting chats from before, failed forks) become the chats' sessions.
    if (this.mirror) await this.mirror.upgradeAll(this).catch((e) => this.log(`telegram mirror: ${e.message}`));
    // Telegram chats appear with their latest messages without being opened first.
    for (const chat of this.store.chats()) {
      if (!chat.synced) await this.syncChat(chat, chat.spawned_key ? FULL_HISTORY : 60).catch((e) => this.log(`sync ${chat.id}: ${e.message}`));
    }
  }

  async syncRoster () {
    let offset = 0;
    const threads = [];
    for (let page = 0; page < 10; page++) {
      const r = await this.oc.request('sessions.list', {
        limit: 100, offset, excludeCron: true, excludeSubagents: true, excludeSystem: true, includeDerivedTitles: true, archived: 'all',
      });
      for (const row of r.sessions || []) {
        this.applySessionRow(row);
        if (isBotThread(row)) threads.push(row);
      }
      if (!r.hasMore || r.nextOffset == null) break;
      offset = r.nextOffset;
    }
    // A bot-made thread can come before the chat it was spawned from (itself maybe such a thread).
    for (let pass = 0; pass < 3; pass++) for (const row of threads) this.applySessionRow(row);
  }

  applySessionRow (row) {
    const kind = this.qualifies(row);
    if (!kind) return null;
    let chat = this.store.chatByKey(row.key);
    const updatedAt = Math.floor((row.lastInteractionAt || row.updatedAt || Date.now()) / 1000);
    // The topic of an app chat copied one way, written in from Telegram: that chat continues it, no new one.
    if (!chat && this.mirror?.claimsTopicSession(row.key, this)) return null;
    if (!chat) {
      const thread = kind === 'bot-thread';
      chat = this.store.createChat({
        sessionKey: row.key, sessionId: row.sessionId || null, title: this.telegramTitle(row), origin: thread ? 'app' : 'telegram',
        archived: !!row.archived, at: updatedAt, ...(thread ? { userId: this.store.chatByKey(row.spawnedBy).user_id } : {}),
      });
      // An app chat from here on (writable, copied to a Telegram topic from his first message there); the label stays its name.
      if (thread) chat = this.store.updateChat(chat.id, { spawned_key: row.key, title_locked: row.label ? 1 : 0 });
      this.emitChat(chat);
      this.subscribe(chat).catch(() => {});
      return chat;
    }
    if (chat.deleted) return null;
    const fields = {};
    if (row.sessionId && row.sessionId !== chat.session_id) fields.session_id = row.sessionId;
    if (updatedAt > chat.updated_at) fields.updated_at = updatedAt;
    if (chat.origin === 'telegram' || chat.spawned_key === row.key) {
      const title = this.telegramTitle(row);
      if (title !== UNTITLED && title !== chat.title && chat.title === UNTITLED) fields.title = title;
    }
    if (Object.keys(fields).length) {
      chat = this.store.updateChat(chat.id, fields);
      this.emitChat(chat);
    }
    return chat;
  }

  async subscribe (chat) {
    if (this.subscribed.has(chat.session_key) || !this.connected) return;
    this.subscribed.add(chat.session_key);
    try {
      await this.oc.request('sessions.messages.subscribe', { key: chat.session_key, agentId: this.agentId });
    } catch (e) {
      this.subscribed.delete(chat.session_key);
      this.log(`subscribe ${chat.session_key}: ${e.message}`);
    }
  }

  // --- transcript mirror ---

  async syncChat (chat, limit = 100) {
    const r = await this.oc.request('chat.history', { sessionKey: chat.session_key, agentId: this.agentId, limit });
    const rows = r.messages || [];
    const changed = [];
    this.store.tx(() => {
      for (const row of rows) this.ingestRow(chat, row, { emit: false, changed });
      for (const runId of new Set(rows.map((r) => r.__openclaw?.runId).filter((id) => this.notes.has(id)))) {
        const live = this.runs.has(runId) || (this.activity.runs.get(runId)?.phase ?? 'done') !== 'done';
        if (!live) this.settleNotes(chat.id, runId, { emit: !!chat.synced });
      }
    });
    // What the sync changed or added in a chat the devices already hold (photos attached to an
    // earlier reply by a sync never showed — stored silently, and the chat's last message was the same, so the app's
    // catch-up had nothing to fetch). A first sync is the whole history: the devices load it themselves.
    if (chat.synced) for (const m of changed) this.emitMessage(m);
    let fresh = this.store.chatById(chat.id);
    const fields = { synced: 1 };
    if (r.sessionId && r.sessionId !== fresh.session_id) fields.session_id = r.sessionId;
    if ((fresh.origin === 'telegram' || fresh.spawned_key) && fresh.title === UNTITLED) {
      const title = this.titleFromMessages(chat.id);
      if (title) fields.title = title;
    }
    if (!fresh.synced) {
      // Everything that existed before Suslik saw the chat counts as read.
      const last = this.store.lastMessage(chat.id);
      if (last) fields.last_read_id = last.id;
    }
    fresh = this.store.updateChat(chat.id, fields);
    this.emitChat(fresh);
    return fresh;
  }

  /**
   * A bot row's text whole. OpenClaw cuts a long one for display (run-text.js), which can end in the middle of a
   * drawing; the row as stored has the rest. The cut text when that row cannot be read or does not start the same.
   */
  wholeText (row, text) {
    if (row?.role !== 'assistant' || truncatedHead(text) == null || !row.__openclaw?.id) return text;
    const stored = this.files?.rawMessage?.(row.__openclaw.id);
    const full = stored ? displayText(messageText(stored)) : '';
    return cutFrom(full, text) ? full : text;
  }

  /** Inserts or maps one transcript row. Returns the stored message (or null if not shown). */
  ingestRow (chat, row, { emit = true, changed = null } = {}) {
    const role = row?.role;
    if (role !== 'user' && role !== 'assistant') return null;
    if (role === 'assistant' && row.provider && (row.timestamp || 0) >= this.newestReply) {
      this.newestReply = row.timestamp || 0;
      this.unmarkedNotes = row.provider === 'anthropic';
    }
    const raw = messageText(row);
    if (isInternalRow(role, raw)) return null;
    const text = this.wholeText(row, displayText(raw));
    const attachments = rowAttachments(row, this.files, chat.user_id);
    if (!text.trim() && !attachments.length) return null;
    const note = !attachments.length && !!workingNote(row);
    const meta = row.__openclaw || {};
    const ocId = meta.id || null;
    const date = Math.floor((row.timestamp || meta.recordTimestampMs || Date.now()) / 1000);
    let msg = ocId ? this.store.messageByOc(chat.id, ocId) : null;
    // A chat forked into its Telegram topic's session already shows the rows the fork copied.
    if (!msg && chat.mirror_since && (date < chat.mirror_since || this.mirror?.isForkedRow(chat.id, ocId))) return null;
    if (msg && note) {
      // A note shown as a reply before this was told apart: off the chat once the run's reply is there.
      if (!msg.hidden && !msg.card && !msg.widget && !msg.favourite_at && !this.notes.get(msg.run_id)?.has(msg.id) && this.store.db.prepare(`SELECT 1 FROM messages
        WHERE chat_id = ? AND run_id = ? AND role = 'assistant' AND hidden = 0 AND id > ?`).get(chat.id, msg.run_id, msg.id)) this.dropMessages(chat, [msg.id]);
      return this.store.message(chat.id, msg.id);
    }
    if (msg) {
      const fields = {};
      // The owner's own sends keep what he wrote: the bot may have got more (a reply's quote, a card answer, context).
      // A reply whose whole text came live keeps it: the transcript cuts long rows for display.
      if (msg.text !== text && !msg.streaming && !(role === 'user' && msg.client_id) && !cutFrom(msg.text, text)) fields.text = text;
      // A bot reply whose files show up later (a late row, an OpenClaw that started attaching them).
      let stored = [];
      try { stored = JSON.parse(msg.attachments || '[]'); } catch { /* reset */ }
      const filesAdded = role === 'assistant' && attachments.length > 0 && !sameFiles(stored, attachments);
      if (filesAdded) fields.attachments = JSON.stringify(dedupeAttachments([...stored, ...attachments]));
      if (Object.keys(fields).length) {
        msg = this.store.updateMessage(chat.id, msg.id, fields);
        if (emit) this.emitMessage(msg);
        else changed?.push(msg);
      }
      if (filesAdded) this.botFilesArrived(chat, msg, row);
      return msg;
    }
    // Rows for messages Suslik already shows: our own sends and streamed replies.
    const candidates = this.store.unmapped(chat.id, role);
    let match = null;
    let byKey = false;
    if (role === 'user') {
      const key = String(row.idempotencyKey || meta.idempotencyKey || '');
      const run = key.endsWith(':user') ? key.slice(0, -5) : key;
      match = candidates.find((m) => (m.run_id && m.run_id === run) || (m.client_id && m.client_id === run));
      byKey = !!match;
    } else if (meta.runId) {
      match = candidates.slice().reverse().find((m) => m.run_id === meta.runId);
    }
    if (!match) match = candidates.find((m) => m.text === text);
    // A bubble streamed under another run id whose stream stopped short (owner's chat: three copies).
    if (!match && role === 'assistant') {
      match = candidates.slice().reverse().find((m) => cutShort(m.text, text) && Math.abs(m.date - date) <= RECENT_SEC);
    }
    if (note) {
      // Kept as a hidden row: the run's live text repeats it, and hidden rows count as shown (runUnshown).
      msg = match ? this.store.updateMessage(chat.id, match.id, { oc_id: ocId, text, streaming: 0 })
        : this.store.addMessage(chat.id, { role, text, date, ocId, runId: meta.runId || null });
      if (match) this.dropMessages(chat, [msg.id]);
      else this.store.q.hideMessage.run(chat.id, msg.id);
      if (msg.run_id) this.notes.set(msg.run_id, (this.notes.get(msg.run_id) || new Set()).add(msg.id));
      return this.store.message(chat.id, msg.id);
    }
    if (match && role === 'user') {
      // Our own send: keep what the app showed (its text and uploaded files), just map the row.
      msg = this.store.updateMessage(chat.id, match.id, { oc_id: ocId });
      // Matched by its idempotency key: OpenClaw has it, so it is no longer waiting in the outbox.
      if (msg.delivery && byKey) msg = this.outboxDelivered(chat, msg);
    } else if (match) {
      const whole = cutFrom(match.text, text) ? match.text : text;
      msg = this.store.updateMessage(chat.id, match.id, { oc_id: ocId, text: whole, streaming: 0, attachments: JSON.stringify(attachments) });
    } else {
      msg = this.store.addMessage(chat.id, { role, text, date, ocId, runId: meta.runId || null, attachments });
    }
    if (date > chat.updated_at) {
      this.store.updateChat(chat.id, { updated_at: date });
    }
    if (role === 'assistant' && attachments.length) this.botFilesArrived(chat, msg, row, { copied: false });
    if (emit) {
      this.emitMessage(msg);
      this.emitChat(this.store.chatById(chat.id));
      // A reply row that lands after its run ended (files, a late transcript row) is copied too.
      if (role === 'assistant' && msg.run_id && !this.runs.has(msg.run_id)) this.mirror?.runFinished(chat.id, msg.run_id);
    } else changed?.push(msg);
    return msg;
  }

  /** A finished run whose notes are all it said (it handed over to a sub-agent): the last one is its reply. */
  settleNotes (chatId, runId, { said = true, emit = true } = {}) {
    const ids = [...(this.notes.get(runId) || [])];
    this.notes.delete(runId);
    if (!ids.length || !said) return;
    const rows = this.store.db.prepare("SELECT id FROM messages WHERE chat_id = ? AND run_id = ? AND role = 'assistant'").all(chatId, runId);
    if (rows.some((m) => !ids.includes(m.id))) return;
    this.store.db.prepare('UPDATE messages SET hidden = 0 WHERE chat_id = ? AND id = ?').run(chatId, ids.at(-1));
    if (emit) this.emitMessage(this.store.message(chatId, ids.at(-1)));
  }

  /**
   * A finished run's rows read again a moment later: OpenClaw sends a reply's transcript row first and adds
   * its files (managed media) to the row afterwards, without another event, so they would never arrive.
   */
  recheckRun (chatId, runId, finished) {
    for (const ms of this.config?.filesRecheckMs || []) {
      const t = setTimeout(async () => {
        const chat = this.store.chatById(chatId);
        if (!chat || chat.deleted || !this.connected) return;
        try {
          const r = await this.oc.request('chat.history', { sessionKey: chat.session_key, agentId: this.agentId, limit: 30 });
          for (const row of r?.messages || []) {
            if (row?.role === 'assistant' && row.__openclaw?.runId === runId) this.ingestRow(this.store.chatById(chatId), row);
          }
          // Some runtimes omit tool details on the socket. Only recheck the run that just finished.
          if (finished) for (const row of r?.messages || []) {
            if (row?.role === 'toolResult' && row.__openclaw?.runId === runId) this.cards?.attachMcpConnect(chat, runId, row);
          }
        } catch (e) {
          this.log(`recheck ${chatId}: ${e.message}`);
        }
      }, ms);
      t.unref?.();
    }
  }

  /**
   * Files on a bot message: managed ones are fetched into Suslik now (the app and Telegram read the copy);
   * one OpenClaw already delivered to the chat's Telegram topic is never posted there again; files added to
   * a message the mirror already copied are posted to the topic on their own (once each).
   */
  botFilesArrived (chat, msg, row, { copied = true } = {}) {
    let atts = [];
    try { atts = JSON.parse(msg.attachments || '[]'); } catch { /* none */ }
    for (const a of atts) {
      const f = a.fileId && this.files?.row(a.fileId);
      if (f?.origin === 'managed') this.files.ensureLocal(f).catch((e) => this.log(`files: bot file ${f.id}: ${e.message}`));
    }
    if (!this.mirror) return;
    if (isDeliveryMirror(row)) this.mirror.deliveredByOpenClaw(chat.id, msg.id);
    else if (copied) this.mirror.filesAdded(chat.id, msg.id);
  }

  /**
   * Admin repair: reads a chat's last `limit` transcript rows again, so files its replies named and Suslik could not
   * attach then are attached now (shown on every device, posted to the chat's Telegram topic like late files).
   */
  async resyncChat (chatId, limit = 200) {
    const chat = this.store.chatById(Number(chatId));
    if (!chat || chat.deleted) throw new BridgeError(404, 'Chat not found');
    const n = Math.max(1, Math.min(Number(limit) || 200, 2000));
    const withFiles = () => this.store.db.prepare("SELECT COUNT(*) n FROM messages WHERE chat_id = ? AND attachments NOT IN ('', '[]')").get(chat.id).n;
    const before = withFiles();
    // chat.history returns a page (tool rows count too): read older pages by offset. Only messages Suslik already
    // has are updated; a repair never adds old rows at the end of the chat.
    let offset = 0;
    let read = 0;
    const changed = [];
    while (read < n) {
      const r = await this.oc.request('chat.history', { sessionKey: chat.session_key, agentId: this.agentId, limit: Math.min(200, n - read), offset });
      const rows = r?.messages || [];
      if (!rows.length) break;
      read += rows.length;
      this.store.tx(() => {
        for (const row of rows) {
          const id = row?.__openclaw?.id;
          if (id && this.store.messageByOc(chat.id, id)) this.ingestRow(chat, row, { emit: false, changed });
        }
      });
      const next = Number(r.nextOffset);
      if (!Number.isFinite(next) || next <= offset) break;
      offset = next;
    }
    for (const m of changed) this.emitMessage(m);
    return { chatId: chat.id, read, changed: changed.length, messagesWithFiles: { before, after: withFiles() } };
  }

  /**
   * Admin repair: attaches a file from OpenClaw's media directory (e.g. outbound/x---<uuid>.pdf) to a bot
   * message, shows it on every device and posts it to the chat's Telegram topic if the message was copied there.
   */
  attachBotFile (chatId, messageId, mediaPath, { telegram = true } = {}) {
    const chat = this.store.chatById(Number(chatId));
    if (!chat || chat.deleted) throw new BridgeError(404, 'Chat not found');
    const msg = this.store.message(chat.id, Number(messageId));
    if (!msg || msg.role !== 'assistant') throw new BridgeError(404, 'No such bot message');
    const f = this.files?.fromMediaUrl(`media://${String(mediaPath || '').replace(/^\/+/, '')}`, chat.user_id);
    if (!f) throw new BridgeError(400, 'Not a file in the bot media directory');
    if (!(f.size > 0)) throw new BridgeError(404, 'File not found in the bot media directory');
    let stored = [];
    try { stored = JSON.parse(msg.attachments || '[]'); } catch { /* reset */ }
    const next = dedupeAttachments([...stored, fileJson(f)]);
    if (sameFiles(stored, next)) return { message: messageJson(msg), changed: false };
    const updated = this.store.updateMessage(chat.id, msg.id, { attachments: JSON.stringify(next) });
    this.emitMessage(updated);
    this.botFilesArrived(chat, updated, null, { copied: telegram });
    return { message: messageJson(updated), changed: true };
  }

  // --- live events ---

  onEvent (name, p) {
    if (!p) return;
    // A sub-agent working for a chat: its own card, never the chat's messages or steps.
    this.background.noteSpawn(name, p);
    if (name !== 'sessions.changed' && p.sessionKey && this.background.onEvent(name, p)) return;
    switch (name) {
      case 'session.message': {
        const chat = this.store.chatByKey(p.sessionKey);
        if (chat && !chat.deleted) {
          this.onActivityRow(chat, p);
          const msg = this.ingestRow(chat, p.message);
          const run = p.message?.__openclaw?.runId && this.runs.get(p.message.__openclaw.runId);
          if (run?.chatId === chat.id && p.message.role === 'toolResult' && p.message.details?.mcpConnect &&
              !p.isHeartbeat && (!p.runId || p.runId === p.message.__openclaw.runId)) {
            const { toolName, toolCallId, isError, details } = p.message;
            (run.connect ||= new Map()).set(toolCallId, { toolName, toolCallId, isError, details: { mcpConnect: details.mcpConnect } });
          }
          if (run && msg && p.message.role === 'assistant' && run.msgId === msg.id) {
            run.msgId = null; // the transcript owns this text now; more text means a new bubble
          }
        }
        break;
      }
      case 'chat':
        this.onChatStream(p);
        break;
      case 'sessions.changed': {
        if (!p.sessionKey) break;
        const row = { ...p, key: p.sessionKey };
        if (p.session && typeof p.session === 'object') Object.assign(row, p.session, { key: p.sessionKey });
        const chat = this.applySessionRow(row);
        if (!chat && row.spawnedBy) this.background.sessionRow(row);
        if (chat && !chat.synced && (chat.origin === 'telegram' || chat.spawned_key)) {
          this.syncChat(chat, chat.spawned_key ? FULL_HISTORY : 60).catch((e) => this.log(`sync ${chat.id}: ${e.message}`));
        }
        break;
      }
      case 'session.tool':
      case 'agent':
        this.onActivityEvent(name, p);
        break;
      case 'session.typing': {
        const chat = this.store.chatByKey(p.sessionKey);
        if (chat && p.actor !== 'user') this.emitTyping(chat.id, !!p.typing);
        break;
      }
      default:
        break;
    }
  }

  /** Some runtimes publish a tool only in a live transcript row. Never start a run from
   * a row, replay history, or forward arguments, tool output or private reasoning blocks.
   * The call id joins these rows to the same steps as the structured event stream. */
  onActivityRow (chat, p) {
    const row = p.message;
    const runId = row?.__openclaw?.runId || p.runId;
    const run = this.activity.runs.get(runId);
    if (!run || run.chatId !== chat.id || run.phase === 'done' || p.isHeartbeat || row?.__openclaw?.isHeartbeat) return;
    if (p.runId && p.runId !== runId) return;
    const at = Number(p.ts) || Date.now();
    if (row?.role === 'toolResult' && row.toolCallId) {
      this.activity.toolEnd(runId, { toolCallId: row.toolCallId, isError: row.isError === true }, at);
      return;
    }
    if (row?.role !== 'assistant' || !Array.isArray(row.content)) return;
    // A row can follow its richer tool event or arrive twice. Don't restart
    // commentary for a tool already on screen or overwrite its live label.
    const known = row.content.some((b) => b?.type === 'toolCall' && run.byTool.has(b.id));
    const note = workingNote(row);
    if (note) this.activity.note(runId, chat.id, note, row.content.find((b) => b?.type === 'toolCall')?.id, at);
    for (const b of row.content) {
      if (!known && b?.type === 'text' && isCommentary(b) && !isStatusNotice(b) && typeof b.text === 'string') {
        this.activity.thinking(runId, chat.id, b.text, at);
      } else if (b?.type === 'toolCall' && b.id && typeof b.name === 'string') {
        this.activity.toolStart(runId, chat.id, { toolCallId: b.id, parentToolCallId: b.parentToolCallId, name: b.name }, at);
      }
    }
  }

  /** Chat of a live run event, or null (unknown, deleted, or a heartbeat run nobody asked for). */
  activityChat (p) {
    if (!p.runId || !p.sessionKey || p.isHeartbeat === true) return null;
    const chat = this.store.chatByKey(p.sessionKey);
    return chat && !chat.deleted ? chat : null;
  }

  /** `session.tool` (tool start/result) and `agent` (thinking, lifecycle) events → thinking steps. */
  onActivityEvent (name, p) {
    const d = p?.data;
    if (!d || typeof d !== 'object') return;
    const stream = p.stream;
    if (name === 'session.tool' || (name === 'agent' && stream === 'tool')) {
      const chat = this.activityChat(p);
      if (!chat) return;
      const at = Number(p.ts) || Date.now();
      if (d.phase === 'start') this.activity.toolStart(p.runId, chat.id, { toolCallId: d.toolCallId, parentToolCallId: d.parentToolCallId, name: d.name, args: d.args }, at);
      else if (d.phase === 'result' || d.phase === 'end') this.activity.toolEnd(p.runId, { toolCallId: d.toolCallId, isError: d.isError === true }, at);
      return;
    }
    if (name !== 'agent') return;
    // Native Codex sends public notes as cumulative preamble items. Its
    // transcript text lacks a commentary signature. Never infer progress
    // from ordinary assistant messages or arbitrary item titles.
    if (stream === 'codex_app_server.lifecycle' || (stream === 'item' && d.kind === 'preamble' && d.source === 'codex-app-server')) {
      const chat = this.activityChat(p);
      if (chat) this.activity.codexProgress(p.runId, chat.id, stream, d, Number(p.ts) || Date.now());
    } else if (stream === 'thinking') {
      const chat = this.activityChat(p);
      if (chat && typeof d.text === 'string') this.activity.thinking(p.runId, chat.id, d.text, Number(p.ts) || Date.now());
    } else if (stream === 'lifecycle' && d.phase === 'start') {
      const chat = this.activityChat(p);
      if (chat) this.activity.start(p.runId, chat.id, Number(d.startedAt) || Number(p.ts) || Date.now());
    } else if (stream === 'lifecycle' && (d.phase === 'end' || d.phase === 'error')) {
      this.activity.ended(p.runId);
    }
  }

  onChatStream (p) {
    const chat = this.store.chatByKey(p.sessionKey);
    if (!chat || chat.deleted || !p.runId) return;
    let run = this.runs.get(p.runId);
    if (!run) {
      run = { chatId: chat.id, msgId: null, text: '' };
      this.runs.set(p.runId, run);
    }
    switch (p.state) {
      case 'status':
        this.activity.start(p.runId, chat.id);
        this.emitTyping(chat.id, true);
        break;
      case 'delta': {
        const snapshot = displayText(p.message ? messageText(p.message) : run.text + (p.deltaText || ''));
        if (p.replace && !snapshot) {
          run.msgId = null;
          run.text = '';
          break;
        }
        if (!snapshot) break;
        run.text = snapshot;
        this.emitTyping(chat.id, true);
        // After a tool call the snapshot repeats the run's earlier replies, which their rows already show.
        const fresh = this.runUnshown(chat.id, p.runId, snapshot).rest;
        // Claude's text may still turn out to be a note: it waits until it is too long for one, or the run ends.
        if (this.unmarkedNotes && run.msgId == null && fresh.trim().length <= NOTE_MAX) break;
        this.activity.answering(p.runId, chat.id);
        if (!fresh) break;
        if (run.msgId == null) {
          const same = this.store.unmapped(chat.id, 'assistant').find((m) => m.run_id === p.runId && m.streaming);
          const msg = same || this.store.addMessage(chat.id, { role: 'assistant', text: fresh, streaming: true, runId: p.runId });
          run.msgId = msg.id;
          this.store.updateChat(chat.id, { updated_at: nowSec() });
          this.emitMessage(msg);
          this.emitChat(this.store.chatById(chat.id));
        } else {
          const msg = this.store.message(chat.id, run.msgId);
          if (msg && msg.streaming) {
            this.store.updateMessage(chat.id, msg.id, { text: fresh });
            this.emitMessage(msg, { throttle: true });
          }
        }
        break;
      }
      case 'final':
      case 'aborted':
      case 'error': {
        const finalText = p.state === 'final' && p.message ? displayText(messageText(p.message)) : '';
        // The final joins every reply of the run; the run's transcript rows already show theirs (one bubble each).
        const { rest, grow } = finalText ? this.runUnshown(chat.id, p.runId, finalText) : { rest: '', grow: [] };
        for (const g of grow) this.emitMessage(this.store.updateMessage(chat.id, g.row.id, { text: g.text }));
        if (run.msgId != null) {
          const msg = this.store.message(chat.id, run.msgId);
          if (msg && msg.streaming && !msg.oc_id && finalText && !rest && !this.runUnshown(chat.id, p.runId, msg.text).rest) {
            // A bubble streamed for text the run's rows show by now: a copy.
            this.dropMessages(chat, [msg.id]);
          } else if (msg) {
            const fields = { streaming: 0 };
            if (rest && msg.streaming) fields.text = rest;
            this.emitMessage(this.store.updateMessage(chat.id, msg.id, fields));
          }
        } else if (rest) {
          // Already shown, e.g. committed by session.message (which joins text blocks with a blank line).
          // Or committed under another run id (a follow-up turn), or this run's bubble whose stream stopped short.
          const recent = this.store.db.prepare('SELECT * FROM messages WHERE chat_id = ? AND role = \'assistant\' AND (run_id = ? OR date >= ?)')
            .all(chat.id, p.runId, nowSec() - RECENT_SEC);
          const shown = recent.some((m) => sameText(m.text, finalText) || sameText(m.text, rest));
          const cut = !shown && recent.slice().reverse().find((m) => m.run_id === p.runId && !m.oc_id && cutShort(m.text, rest));
          if (cut) {
            this.emitMessage(this.store.updateMessage(chat.id, cut.id, { text: rest, streaming: 0 }));
          } else if (!shown) {
            const msg = this.store.addMessage(chat.id, { role: 'assistant', text: rest, runId: p.runId });
            this.emitMessage(msg);
          }
        }
        if (p.state === 'error') {
          // OpenClaw usually commits the provider's refusal as a transcript row too (owner's chat: every
          // refusal shown twice, plain and with ⚠️). Show the error once: not when this run already shows that text.
          const why = stripWarn(p.errorMessage) || 'The bot failed to answer';
          const shownErr = this.store.db.prepare('SELECT text FROM messages WHERE chat_id = ? AND run_id = ? AND role = \'assistant\'').all(chat.id, p.runId)
            .some((m) => sameText(stripWarn(m.text), why));
          if (!shownErr) {
            const msg = this.store.addMessage(chat.id, { role: 'assistant', text: `⚠️ ${why}`, runId: p.runId });
            this.emitMessage(msg);
          }
        }
        this.settleNotes(chat.id, p.runId, { said: !!finalText });
        // Close any bubble of this run left open (e.g. stream cut by a tool call).
        for (const m of this.store.db.prepare('SELECT * FROM messages WHERE chat_id = ? AND run_id = ? AND streaming = 1').all(chat.id, p.runId)) {
          this.emitMessage(this.store.updateMessage(chat.id, m.id, { streaming: 0 }));
        }
        this.runs.delete(p.runId);
        // Cards the bot made in this run go onto its last reply now.
        this.cards?.attachPending(chat.id, p.runId);
        this.widgets?.attachPending(chat.id, p.runId);
        this.macTools?.attachPending(chat.id, p.runId);
        if (p.state === 'final' && run.chatId === chat.id && run.connect) {
          for (const row of run.connect.values()) this.cards?.attachMcpConnect(chat, p.runId, row);
        }
        // The steps belong to the run's first reply bubble ("Thought for N s" above it).
        const reply = this.store.db.prepare('SELECT id FROM messages WHERE chat_id = ? AND run_id = ? AND role = \'assistant\' AND hidden = 0 ORDER BY id LIMIT 1').get(chat.id, p.runId);
        this.activity.finish(p.runId, { messageId: reply?.id ?? null });
        this.mirror?.runFinished(chat.id, p.runId);
        if (p.state !== 'error') this.recheckRun(chat.id, p.runId, p.state === 'final');
        this.emitTyping(chat.id, false);
        this.emitChat(this.store.chatById(chat.id));
        break;
      }
      default:
        break;
    }
  }

  // --- app operations ---

  requireChat (id, userId) {
    const chat = this.store.chatById(Number(id));
    if (!chat || (userId != null && chat.user_id !== userId)) throw new BridgeError(404, 'Chat not found');
    return chat;
  }

  async history (chatId, beforeId, limit, userId) {
    let chat = this.requireChat(chatId, userId);
    if (!chat.synced && this.connected) {
      chat = await this.syncChat(chat, 200);
    }
    const n = Math.max(1, Math.min(Number(limit) || 50, 200));
    const rows = this.store.messagesBefore(chat.id, Number(beforeId) || 0, n + 1);
    const hasMore = rows.length > n;
    return { messages: (hasMore ? rows.slice(1) : rows).map(messageJson), hasMore };
  }

  /**
   * Catch-up for an app whose live stream was down: messages after `afterId`, oldest first, in
   * their stored state (a reply that finished meanwhile comes back final; one still being
   * written comes back with what is stored so far and keeps arriving over the stream).
   * `after` is echoed so the app can tell this answer from an older gateway's newest page.
   */
  async historyAfter (chatId, afterId, limit, userId) {
    let chat = this.requireChat(chatId, userId);
    if (!chat.synced && this.connected) {
      chat = await this.syncChat(chat, 200);
    }
    const after = Math.max(0, Math.floor(Number(afterId)) || 0);
    const n = Math.max(1, Math.min(Number(limit) || 100, 200));
    const rows = this.store.messagesAfter(chat.id, after, n + 1);
    const hasMore = rows.length > n;
    return { messages: (hasMore ? rows.slice(0, n) : rows).map(messageJson), hasMore, after };
  }

  /**
   * Deletes messages in Suslik (every device of this account). OpenClaw keeps its transcript;
   * the rows stay hidden here so a resync does not bring them back.
   */
  deleteMessages (chatId, messageIds, userId) {
    const chat = this.requireChat(chatId, userId);
    const ids = [...new Set((Array.isArray(messageIds) ? messageIds : []).map(Number).filter((n) => Number.isInteger(n) && n > 0))].slice(0, 1000);
    return { deleted: this.dropMessages(chat, ids) };
  }

  /** Hides messages of a chat and tells every device of its owner (`messages.deleted`). Returns the ids hidden now. */
  dropMessages (chat, ids) {
    const gone = ids.filter((id) => this.store.q.hideMessage.run(chat.id, id).changes > 0);
    if (gone.length) {
      this.emit('messages.deleted', { chatId: chat.id, messageIds: gone }, chat.user_id);
      this.emitChat(this.store.chatById(chat.id));
    }
    return gone;
  }

  /**
   * What of a run's live text (final reply or stream snapshot) the run's transcript rows do not show yet (run-text.js).
   * Hidden rows count as shown: a reply the owner deleted does not come back.
   */
  runUnshown (chatId, runId, text) {
    const rows = this.store.db.prepare(`SELECT id, text FROM messages WHERE chat_id = ? AND run_id = ? AND role = 'assistant' AND oc_id IS NOT NULL
      ORDER BY id`).all(chatId, runId);
    return unshownText(text, rows);
  }

  /**
   * Stars a message (or takes the star off) for the chat's owner. Every device gets it as a message update; the
   * message JSON says `favourite: true`. Idempotent.
   */
  setFavourite (chatId, messageId, on, userId, { at } = {}) {
    const chat = this.requireChat(chatId, userId);
    const msg = this.store.message(chat.id, Number(messageId));
    if (!msg || msg.hidden) throw new BridgeError(404, 'Message not found');
    // feature: chats.sync.pins_favourites
    // The newest change of a star wins (`at`, ms, when it was made on the device): a star or unstar queued offline
    // never undoes a later one from another device.
    const when = changeTime(at);
    if (when < msg.favourite_changed_at) return { message: messageJson(msg), changed: false };
    if ((msg.favourite_at > 0) === !!on) {
      this.store.updateMessage(chat.id, msg.id, { favourite_changed_at: when });
      return { message: messageJson(msg), changed: false };
    }
    const updated = this.store.updateMessage(chat.id, msg.id, { favourite_at: on ? Math.max(1, Math.floor(when / 1000)) : 0, favourite_changed_at: when });
    // Straight out, not through emitMessage: a finished long reply must not be revealed again by the pacer.
    this.emit('message', messageJson(updated), chat.user_id);
    // The Favourites lists on every device change at once, the message's chat open there or not.
    this.emit('favourite', {
      chatId: chat.id, messageId: updated.id, favourite: !!on, favouritedAt: updated.favourite_at,
      ...(on ? { entry: this.favouriteJson(updated) } : {}),
    }, chat.user_id);
    return { message: messageJson(updated), changed: true };
  }

  /** One item of the Favourites list (GET /api/v1/favourites, the `favourite` event). */
  favouriteJson (row) {
    return { chatId: row.chat_id, chatTitle: chatJson(this.store.chatById(row.chat_id), null).title, favouritedAt: row.favourite_at, message: messageJson(row) };
  }

  // feature: chats.sync.pins_favourites
  // feature: chats.sync.drafts
  /** Every unsent draft of the account (and the ones cleared lately, `empty`), newest first. */
  drafts (userId) {
    return { drafts: this.draftStore.list(userId) };
  }

  draft (chatId, userId) {
    return this.draftStore.get(this.requireChat(chatId, userId));
  }

  /** Sets (or, when empty, clears) a chat's draft as of `at` from `device`; the newest change of a chat wins. */
  putDraft (chatId, body, userId, { at, device = null } = {}) {
    const chat = this.requireChat(chatId, userId);
    try {
      return this.draftStore.put(chat, body, { at, device });
    } catch (e) {
      if (e instanceof DraftError) throw new BridgeError(e.status, e.message);
      throw e;
    }
  }

  clearDraft (chatId, userId, { at, device = null } = {}) {
    return this.draftStore.clear(this.requireChat(chatId, userId), { at, device });
  }

  /** The account's pinned chats, top first. */
  pins (userId) {
    return { chatIds: pinnedIds(this.store, userId) };
  }

  /** Pins (to the top) or unpins a chat as of `at` (ms; the newest change of a chat wins). */
  setPinned (chatId, on, userId, { at } = {}) {
    const chat = this.requireChat(chatId, userId);
    const changed = setPin(this.store, chat, !!on, changeTime(at));
    this.emitPins(chat.user_id, changed);
    return { ...this.pins(chat.user_id), changed: changed.length > 0 };
  }

  /** Puts the pinned chats among [chatIds] on top in that order (the others after them), as of `at`. */
  reorderPins (chatIds, userId, { at } = {}) {
    const moved = reorderPins(this.store, userId, chatIds, changeTime(at));
    this.emitPins(userId, moved);
    return { ...this.pins(userId), changed: moved.length > 0 };
  }

  /** Every device hears each chat whose pin or place changed, then the whole order (`pins` event). */
  emitPins (userId, changedIds) {
    if (!changedIds.length) return;
    for (const id of changedIds) this.emitChat(this.store.chatById(id));
    this.emit('pins', this.pins(userId), userId);
  }

  /** The owner's starred messages, newest star first, each with its chat; deleted chats and messages left out. */
  favourites (userId, { limit = 200 } = {}) {
    const n = Math.max(1, Math.min(500, Number(limit) || 200));
    const rows = this.store.db.prepare(`SELECT m.* FROM messages m JOIN chats c ON c.id = m.chat_id
      WHERE c.user_id = ? AND c.deleted = 0 AND m.hidden = 0 AND m.favourite_at > 0
      ORDER BY m.favourite_at DESC, m.chat_id DESC, m.id DESC LIMIT ?`).all(userId, n);
    const titles = new Map();
    const title = (id) => {
      if (!titles.has(id)) titles.set(id, chatJson(this.store.chatById(id), null).title);
      return titles.get(id);
    };
    return { favourites: rows.map((r) => ({ chatId: r.chat_id, chatTitle: title(r.chat_id), favouritedAt: r.favourite_at, message: messageJson(r) })) };
  }

  /**
   * Every file in the owner's chats, both ways (his uploads and the bot's), newest message first: each with its chat,
   * message, date and who sent it. `kind` keeps one kind (photo, video, document, audio, voice; "audio" also takes
   * voice notes), `q` matches the file name, `chatId` keeps one chat. Paged by message: `before` is the `next` cursor
   * of the previous page. Hidden messages and deleted chats are left out.
   */
  listFiles (userId, { limit = 100, before = '', kind = '', type = '', q = '', chatId = 0 } = {}) {
    const n = Math.max(1, Math.min(500, Number(limit) || 100));
    const kinds = { photo: ['photo'], video: ['video'], document: ['document'], audio: ['audio', 'voice'], voice: ['voice'] };
    const want = kind ? kinds[String(kind)] : null;
    if (kind && !want) throw new BridgeError(400, 'kind is one of photo, video, document, audio, voice');
    // feature: files.sort_search
    const types = String(type || '').split(',').map((t) => t.trim()).filter(Boolean);
    if (types.some((t) => !FILE_TYPES.includes(t))) throw new BridgeError(400, `type is a comma-separated list of ${FILE_TYPES.join(', ')}`);
    const needle = String(q || '').trim().toLowerCase();
    const one = Number(chatId) || 0;
    if (one) this.requireChat(one, userId);
    // Cursor: "<date>.<chatId>.<messageId>" of the last message the previous page went through.
    const cur = /^(\d+)\.(\d+)\.(\d+)$/.exec(String(before || ''));
    const args = [userId];
    let where = "c.user_id = ? AND c.deleted = 0 AND m.hidden = 0 AND m.attachments IS NOT NULL AND m.attachments NOT IN ('', '[]')";
    if (one) { where += ' AND m.chat_id = ?'; args.push(one); }
    if (cur) {
      where += ' AND (m.date < ? OR (m.date = ? AND (m.chat_id < ? OR (m.chat_id = ? AND m.id < ?))))';
      args.push(Number(cur[1]), Number(cur[1]), Number(cur[2]), Number(cur[2]), Number(cur[3]));
    }
    const stmt = this.store.db.prepare(`SELECT m.* FROM messages m JOIN chats c ON c.id = m.chat_id WHERE ${where}
      ORDER BY m.date DESC, m.chat_id DESC, m.id DESC LIMIT 200`);
    const titles = new Map();
    const title = (id) => {
      if (!titles.has(id)) titles.set(id, chatJson(this.store.chatById(id), null).title);
      return titles.get(id);
    };
    const out = [];
    let last = null;
    let more = false;
    let page = stmt.all(...args);
    while (page.length) {
      for (const r of page) {
        if (out.length >= n) { more = true; break; }
        let atts = [];
        try { atts = JSON.parse(r.attachments || '[]'); } catch { /* none */ }
        atts.forEach((a, index) => {
          if (want && !want.includes(a.kind)) return;
          if (needle && !String(a.name || '').toLowerCase().includes(needle)) return;
          const t = fileType(a);
          if (types.length && !types.includes(t)) return;
          out.push({ ...a, type: t, index, chatId: r.chat_id, chatTitle: title(r.chat_id), messageId: r.id, date: r.date, from: r.role === 'user' ? 'owner' : 'bot' });
        });
        last = r;
      }
      if (more || page.length < 200) break;
      const nextArgs = args.slice(0, one ? 2 : 1);
      const w = where.replace(/ AND \(m\.date < \?.*$/, '');
      page = this.store.db.prepare(`SELECT m.* FROM messages m JOIN chats c ON c.id = m.chat_id WHERE ${w}
        AND (m.date < ? OR (m.date = ? AND (m.chat_id < ? OR (m.chat_id = ? AND m.id < ?))))
        ORDER BY m.date DESC, m.chat_id DESC, m.id DESC LIMIT 200`).all(...nextArgs, last.date, last.date, last.chat_id, last.chat_id, last.id);
    }
    return { files: out, next: more && last ? `${last.date}.${last.chat_id}.${last.id}` : null };
  }

  /**
   * The chat a bot notification continues in: made on first use (his tap, or at once with `chat.open`), its first
   * (bot) message is the notification with its card under it, and the first message sent to OpenClaw from it (a
   * reply, an action, the card's answer) carries both as context.
   * `look`: { title, emoji } for a chat made at once (title defaults to the notification's), `card`: the card in its
   * stored shape (inbox.js), `unread`: the chat counts its message as unread (made before he saw it).
   */
  async inboxChat (item, userId, { look = null, card = null, unread = false } = {}) {
    if (item.chatId) {
      const existing = this.store.chatById(item.chatId);
      if (existing && existing.user_id === userId && !existing.deleted) return existing;
    }
    const view = await this.createChat((look?.title || item.title).slice(0, 80), userId);
    if (look?.emoji) this.store.updateChat(view.id, { custom_emoji: look.emoji, avatar_mode: 'emoji' });
    let seed = seedText(item);
    const msg = this.store.addMessage(view.id, { role: 'assistant', text: seed });
    if (card && this.cards) {
      const cardId = this.cards.attachToMessage(this.store.chatById(view.id), msg.id, card, item.id);
      seed = `${seed}\n\n${cardContext(cardId, card)}`;
    }
    this.store.updateChat(view.id, { seed_context: seed, last_read_id: unread ? 0 : msg.id, updated_at: nowSec() });
    const chat = this.store.chatById(view.id);
    this.emitChat(chat);
    return chat;
  }

  /**
   * A notification's chat made at once (`chat.open`): the chat as above, then its OpenClaw session like any app chat's
   * after its first message (with the Telegram mirror on, the session of its new forum topic, where the
   * notification and its card are posted too). Without the bot right now it stays a draft: the session comes with
   * his first message, as for any new chat. Returns the chat row.
   */
  async openInboxChat (item, userId, { look = null, card = null, onChat = null } = {}) {
    let chat = await this.inboxChat(item, userId, { look, card, unread: true });
    onChat?.(chat);
    if (!chat.session_key.startsWith('draft:') || !this.connected) return chat;
    try {
      chat = await this.ensureSession(chat, null, chat.title);
    } catch (e) {
      this.log(`inbox ${item.id}: chat ${chat.id} waits for its session: ${e.message}`);
      return this.store.chatById(chat.id);
    }
    this.emitChat(chat);
    if (this.mirror?.topic(chat.id)) {
      const first = this.store.db.prepare("SELECT id FROM messages WHERE chat_id = ? AND role = 'assistant' ORDER BY id LIMIT 1").get(chat.id);
      if (first) this.mirror.enqueue(chat.id, () => this.mirror.copy(chat.id, first.id, ''));
      const c = this.store.db.prepare('SELECT id FROM cards WHERE chat_id = ? AND message_id = ?').get(chat.id, first?.id ?? -1);
      if (c) this.mirror.cardAttached(chat.id, c.id);
    }
    return chat;
  }

  /** The whole chat as Markdown, oldest message first (see export.js). */
  /** Background work of one chat (newest 20 tasks and their helpers, oldest first). */
  chatBackground (chatId, userId) {
    const chat = this.requireChat(chatId, userId);
    return { items: this.background.forChat(chat.id) };
  }

  /** Stop a background task (and its helpers). */
  async cancelBackground (id, userId) {
    if (!this.background.item(id, userId)) throw new BridgeError(404, 'No such background task');
    if (!this.connected) throw new BridgeError(503, 'The bot is not reachable');
    return { item: await this.background.cancel(id, userId) };
  }

  async exportChat (chatId, userId, now) {
    let chat = this.requireChat(chatId, userId);
    if (!chat.synced && this.connected) {
      chat = await this.syncChat(chat, 200);
    }
    const rows = [];
    let before = 0;
    for (let page = 0; page < 200; page++) {
      const batch = this.store.messagesBefore(chat.id, before, 500);
      if (!batch.length) break;
      rows.unshift(...batch.map(messageJson));
      before = batch[0].id;
      if (batch.length < 500) break;
    }
    return { filename: exportFileName(chat.title, now ?? nowSec()), markdown: chatMarkdown(chat, rows, { now }) };
  }

  /**
   * A new chat is local until its first message: no OpenClaw session is created for chats
   * that are opened and left empty (they are also not listed).
   */
  async createChat (title, userId = 1) {
    const chat = this.store.createChat({ sessionKey: `draft:${crypto.randomUUID()}`, sessionId: null, title: String(title || '').trim().slice(0, 128), origin: 'app', userId });
    this.store.updateChat(chat.id, { synced: 1, title_locked: chat.title ? 1 : 0 });
    return this.chatView(this.store.chatById(chat.id));
  }

  /**
   * "Discuss" / "Ask Suslik" on recordings in Meetings: a Suslik chat about them. With the Telegram mirror on, its
   * OpenClaw session is its forum topic's own session (agent:<id>:main:thread:<chat>:<topic>, as for any app chat),
   * and the meetings service is told that topic is about the recordings, so the meeting-discuss-context hook loads their
   * summaries into every turn, whether he writes in the app or in the topic. Without the mirror the session key
   * carries a Suslik topic id instead (agent:<id>:suslik:meeting:<2e9 + chat id>), bound the same way. The gateway
   * also fetches their transcripts and builds the chat's full context (meeting-context.js, within a character
   * budget): it goes to OpenClaw as a hidden preface of the first message from the app, so it is in the session's
   * history for every later turn. The chat's first (bot) line names the meetings, each a suslik://meeting link, and
   * says when transcripts had to be trimmed.
   *
   * Idempotent: `clientKey` (one per tap in the app) returns the chat that key made, and a request already running
   * for it is joined; without a key, the same selection again within DISCUSS_REPEAT_S gets the same chat.
   */
  async discussMeetings (recordingIds, userId, meetingsApi, { clientKey = null } = {}) {
    if (userId !== 1) throw new BridgeError(403, 'Meetings are only available to the owner');
    if (!meetingsApi) throw new BridgeError(501, 'Meetings are not enabled on this server');
    const ids = [...new Set((Array.isArray(recordingIds) ? recordingIds : []).map(String))].filter((s) => /^[0-9A-Za-z-]{8,64}$/.test(s)).slice(0, 20);
    if (!ids.length) throw new BridgeError(400, 'recordingIds required');
    const ck = String(clientKey || '').slice(0, 64);
    const reqKey = ck ? `key:${ck}` : `ids:${[...ids].sort().join(',')}`;
    this.discussInFlight ??= new Map();
    const flight = `${userId}:${reqKey}`;
    const running = this.discussInFlight.get(flight);
    if (running) return running;
    const prior = this.store.db.prepare('SELECT chat_id FROM discussion_requests WHERE user_id = ? AND req_key = ? AND created_at >= ?')
      .get(userId, reqKey, ck ? 0 : nowSec() - DISCUSS_REPEAT_S);
    const priorChat = prior && this.store.chatById(prior.chat_id);
    if (priorChat && !priorChat.deleted && priorChat.user_id === userId) return { ...this.chatView(priorChat), reused: true };
    const p = this.discussMeetingsOnce(ids, userId, meetingsApi).then((r) => {
      this.store.db.prepare('INSERT OR REPLACE INTO discussion_requests (user_id, req_key, chat_id, created_at) VALUES (?, ?, ?, ?)').run(userId, reqKey, r.id, nowSec());
      return r;
    }).finally(() => this.discussInFlight.delete(flight));
    this.discussInFlight.set(flight, p);
    return p;
  }

  async discussMeetingsOnce (ids, userId, meetingsApi) {
    const minted = await meetingsApi('POST', '/v1/discussions', { recording_ids: ids });
    const view = await this.createChat('', userId);
    // The meetings service keeps topic ids below 2^31 (Telegram's range); Suslik's start high in it, clear of real topics.
    const topic = SUSLIK_TOPIC_BASE + view.id;
    await meetingsApi('POST', `/v1/discussions/${encodeURIComponent(minted.start_payload)}/thread`, { thread_id: topic });
    // What the bot needs about each recording, then every transcript (a few at a time).
    let rows = (minted.recordings || []).map((r) => ({ id: r.id, title: r.title }));
    try {
      const full = await meetingsApi('GET', `/v1/discussions/threads/${topic}`);
      if (Array.isArray(full?.recordings) && full.recordings.length) rows = full.recordings;
    } catch (e) {
      this.log(`discussion ${topic}: ${e.message}`);
    }
    const order = new Map(ids.map((id, i) => [id, i]));
    rows = rows.filter((r) => order.has(r.id)).sort((a, b) => order.get(a.id) - order.get(b.id));
    const details = {};
    const queue = rows.map((r) => r.id);
    await Promise.all(Array.from({ length: Math.min(4, queue.length) }, async () => {
      for (let id = queue.shift(); id; id = queue.shift()) {
        try {
          details[id] = await meetingsApi('GET', `/v1/recordings/${encodeURIComponent(id)}/detail`);
        } catch (e) {
          this.log(`transcript ${id}: ${e.message}`);
        }
      }
    }));
    const ctx = buildMeetingContext(rows, details, { budget: this.config.meetingContextChars || DEFAULT_BUDGET });
    let chat = this.store.updateChat(view.id, { title: ctx.title.slice(0, 128), title_locked: 1, meeting_ids: JSON.stringify(rows.map((r) => r.id)) });
    chat = (await this.meetingTopicSession(chat, meetingsApi, ctx.title)) || await this.ensureSession(chat, `agent:${this.agentId}:suslik:meeting:${topic}`);
    this.store.updateChat(chat.id, { meeting_context: ctx.prompt });
    const seed = this.store.addMessage(chat.id, { role: 'assistant', text: ctx.message });
    this.store.updateChat(chat.id, { last_read_id: seed.id, updated_at: nowSec() });
    // The topic opens with the same line, so Telegram shows what it is about.
    if (this.mirror?.topic(chat.id)?.shared) this.mirror.enqueue(chat.id, () => this.mirror.copy(chat.id, seed.id, ''));
    this.emitChat(this.store.chatById(chat.id));
    return { ...this.chatView(this.store.chatById(chat.id)), context: { meetings: rows.length, trimmed: ctx.trimmed, chars: ctx.prompt.length } };
  }

  /**
   * "Chat about these" on chats selected in the chat list: a new chat seeded with what was said in each (chat-merge.js,
   * inside a character budget). The context goes to OpenClaw as a hidden preface of his first message, as for meeting
   * chats; the chat's first (bot) line names the source chats, each a suslik://chat link. Telegram chats count too
   * (read, never written). Idempotent like discussMeetings: `clientKey` returns the chat that key made.
   */
  async mergeChats (chatIds, userId, { clientKey = null } = {}) {
    const ids = [...new Set((Array.isArray(chatIds) ? chatIds : []).map(Number).filter((n) => Number.isInteger(n) && n > 0))];
    if (ids.length < MERGE_MIN || ids.length > MERGE_MAX) throw new BridgeError(400, `Pick ${MERGE_MIN} to ${MERGE_MAX} chats`);
    const rows = ids.map((id) => this.store.chatById(id));
    if (rows.some((c) => !c || c.deleted || c.user_id !== userId)) throw new BridgeError(404, 'Chat not found');
    const ck = String(clientKey || '').slice(0, 64);
    const reqKey = ck ? `chats-key:${ck}` : `chats:${[...ids].sort((a, b) => a - b).join(',')}`;
    this.discussInFlight ??= new Map();
    const flight = `${userId}:${reqKey}`;
    const running = this.discussInFlight.get(flight);
    if (running) return running;
    const prior = this.store.db.prepare('SELECT chat_id FROM discussion_requests WHERE user_id = ? AND req_key = ? AND created_at >= ?')
      .get(userId, reqKey, ck ? 0 : nowSec() - DISCUSS_REPEAT_S);
    const priorChat = prior && this.store.chatById(prior.chat_id);
    if (priorChat && !priorChat.deleted && priorChat.user_id === userId) return { ...this.chatView(priorChat), reused: true };
    const p = (async () => {
      const sources = rows.map((c) => ({
        id: c.id, title: displayTitle(c), origin: c.origin,
        messages: this.store.messagesBefore(c.id, 0, MERGE_MESSAGES_MAX),
      }));
      const ctx = buildChatsContext(sources, { budget: this.config.mergeContextChars || MERGE_BUDGET });
      const view = await this.createChat('', userId);
      let chat = this.store.updateChat(view.id, { title: ctx.title, title_locked: 1, source_chat_ids: JSON.stringify(ids), meeting_context: ctx.prompt });
      const seed = this.store.addMessage(chat.id, { role: 'assistant', text: ctx.message });
      chat = this.store.updateChat(chat.id, { last_read_id: seed.id, updated_at: nowSec() });
      this.store.db.prepare('INSERT OR REPLACE INTO discussion_requests (user_id, req_key, chat_id, created_at) VALUES (?, ?, ?, ?)').run(userId, reqKey, chat.id, nowSec());
      this.emitChat(chat);
      return { ...this.chatView(chat), context: { chats: ids.length, trimmed: ctx.trimmed, chars: ctx.prompt.length } };
    })().finally(() => this.discussInFlight.delete(flight));
    this.discussInFlight.set(flight, p);
    return p;
  }

  /**
   * A meeting chat's Telegram topic and its session (the topic's own, bound to the recordings in the meetings service).
   * Null when the mirror is off or Telegram/the meetings service/OpenClaw refused: the caller uses a Suslik meeting key.
   */
  async meetingTopicSession (chat, meetingsApi, title) {
    if (!this.mirror) return null;
    const key = await this.mirror.sessionKeyForNewChat(chat, title);
    if (!key) return null;
    try {
      await this.bindMeetingThread(chat, this.mirror.topic(chat.id).thread_id, meetingsApi);
      const r = await this.oc.request('sessions.create', { agentId: this.agentId, key });
      if (!r?.key) throw new Error('no session');
      const fresh = this.store.updateChat(chat.id, { session_key: r.key, session_id: r.sessionId || null });
      await this.subscribe(fresh);
      return fresh;
    } catch (e) {
      this.log(`meeting topic for chat ${chat.id}: ${e.message}`);
      this.mirror.markOneWay(chat.id); // forked into it later (TelegramMirror.upgrade)
      return null;
    }
  }

  /** The meetings service: Telegram topic `threadId` is about this chat's recordings (what the meeting hook looks up). */
  async bindMeetingThread (chat, threadId, meetingsApi = this.meetingsApi) {
    if (!meetingsApi) throw new Error('meetings are not enabled');
    let ids = [];
    try { ids = JSON.parse(chat.meeting_ids || '[]'); } catch { /* none */ }
    if (!Array.isArray(ids) || !ids.length) throw new Error(`chat ${chat.id} has no recordings`);
    const minted = await meetingsApi('POST', '/v1/discussions', { recording_ids: ids });
    await meetingsApi('POST', `/v1/discussions/${encodeURIComponent(minted.start_payload)}/thread`, { thread_id: threadId });
  }

  /**
   * Gives a draft chat its OpenClaw session (on the first message). With the Telegram mirror on,
   * that is the session of the chat's new forum topic, so both are one conversation.
   */
  async ensureSession (chat, key = null, titleHint = '') {
    if (!chat.session_key.startsWith('draft:')) return chat;
    if (!this.connected) throw new BridgeError(503, 'The bot is not reachable right now');
    if (!key && this.mirror) {
      const topicKey = await this.mirror.sessionKeyForNewChat(chat, titleHint);
      if (topicKey) {
        try {
          const r = await this.oc.request('sessions.create', { agentId: this.agentId, key: topicKey });
          if (r?.key) {
            const fresh = this.store.updateChat(chat.id, { session_key: r.key, session_id: r.sessionId || null });
            await this.subscribe(fresh);
            return fresh;
          }
        } catch (e) {
          // The bot went away meanwhile: the outbox tries again later, with the same topic.
          if (isTransientSendError(e)) throw e;
          this.log(`topic session for chat ${chat.id}: ${e.message}`);
        }
        this.mirror.markOneWay(chat.id);
      }
    }
    const r = await this.oc.request('sessions.create', { agentId: this.agentId, ...(key ? { key } : {}) });
    if (!r?.key) throw new BridgeError(502, 'OpenClaw did not create a session');
    const fresh = this.store.updateChat(chat.id, { session_key: r.key, session_id: r.sessionId || null });
    await this.subscribe(fresh);
    return fresh;
  }

  async updateChat (chatId, { title, archived, pinned, muted, markedUnread }, userId) {
    let chat = this.requireChat(chatId, userId);
    const fields = {};
    if (typeof title === 'string') fields.title = title.trim().slice(0, 128);
    if (typeof title === 'string') fields.title_locked = fields.title ? 1 : 0; // the user's own name wins over auto naming
    if (typeof muted === 'boolean') fields.muted = muted ? 1 : 0;
    if (typeof markedUnread === 'boolean') fields.marked_unread = markedUnread ? 1 : 0;
    if (typeof archived === 'boolean' && archived !== !!chat.archived) {
      if (chat.origin === 'app' && this.connected && !chat.session_key.startsWith('draft:')) {
        // Mirrors the archive state in OpenClaw so the Control UI agrees.
        await this.oc.request('sessions.patch', { key: chat.session_key, archived, expectedSessionId: chat.session_id || undefined })
          .catch((e) => this.log(`archive ${chat.session_key}: ${e.message}`));
      }
      fields.archived = archived ? 1 : 0;
    }
    chat = this.store.updateChat(chat.id, fields);
    // Pin through the pins order (a new pin goes on top), as PUT /api/v1/pins/:id.
    const pinChanged = typeof pinned === 'boolean' ? setPin(this.store, chat, pinned, changeTime()) : [];
    chat = this.store.chatById(chat.id);
    if (!pinChanged.includes(chat.id)) this.emitChat(chat);
    this.emitPins(chat.user_id, pinChanged);
    return this.chatView(chat);
  }

  async deleteChat (chatId, userId, { deleteTranscript = false } = {}) {
    const chat = this.requireChat(chatId, userId);
    // Test accounts leave nothing behind in OpenClaw.
    if (chat.user_id !== 1) deleteTranscript = true;
    if (chat.origin === 'app' && this.connected && !chat.session_key.startsWith('draft:')) {
      try {
        await this.oc.request('sessions.patch', { key: chat.session_key, archived: true, expectedSessionId: chat.session_id || undefined });
        await this.oc.request('sessions.delete', { key: chat.session_key, archivedOnly: true, deleteTranscript, expectedSessionId: chat.session_id || undefined });
      } catch (e) {
        this.log(`delete ${chat.session_key}: ${e.message}`);
      }
    }
    // Telegram sessions stay in OpenClaw; Suslik only stops showing them.
    this.store.updateChat(chat.id, { deleted: 1 });
    this.draftStore.dropChat(chat.id);
    this.emit('chat.deleted', { chatId: chat.id }, chat.user_id);
  }

  /** Removes every chat of a (test) account, including its OpenClaw sessions and transcripts. */
  async deleteUserChats (userId) {
    if (userId === 1) throw new Error('refusing to wipe the owner');
    let n = 0;
    for (const chat of this.store.chats(userId)) {
      await this.deleteChat(chat.id, userId, { deleteTranscript: true });
      n++;
    }
    this.store.db.prepare('DELETE FROM chats WHERE user_id = ?').run(userId);
    this.draftStore.dropUser(userId);
    return n;
  }

  requireFiles () {
    if (!this.files) throw new BridgeError(501, 'Attachments are not enabled on this server');
    return this.files;
  }

  /**
   * Small files travel inline in chat.send (OpenClaw stores them and shows images to the
   * model); every other file is already on disk where the agent can read it, so the prompt
   * names its path.
   */
  promptWithFiles (text, rows) {
    const notes = [];
    // All of it travels in one WebSocket frame as base64: several files that each fit can together exceed OpenClaw's
    // limit, and it would drop the connection. Images first, as only inline ones reach the model as pictures.
    const frame = Number(this.oc?.hello?.policy?.maxPayload) || DEFAULT_MAX_PAYLOAD;
    let budget = Math.floor((frame - FRAME_RESERVE_BYTES) * 3 / 4);
    const inline = new Set();
    const isImage = (r) => r.mime.startsWith('image/');
    for (const r of [...rows.filter(isImage), ...rows.filter((x) => !isImage(x))]) {
      const max = Math.min(this.config.inlineMaxBytes, isImage(r) ? INLINE_IMAGE_MAX_BYTES : Infinity, budget);
      if (r.size <= max) {
        inline.add(r);
        budget -= r.size;
      }
    }
    const attachments = [];
    for (const r of rows) {
      if (inline.has(r)) {
        attachments.push({ type: isImage(r) ? 'image' : 'file', mimeType: r.mime, fileName: r.name, origin: 'file', content: this.files.readBase64(r), sizeBytes: r.size,
          ...(r.width ? { width: r.width, height: r.height } : {}), ...(r.duration ? { durationMs: r.duration * 1000 } : {}) });
      } else {
        notes.push(`[file attached: ${this.files.agentPath(r)} (${r.name}, ${r.mime}, ${r.size} bytes)]`);
      }
    }
    const message = [text, ...notes].filter(Boolean).join('\n');
    return { message, attachments };
  }

  /** Messages of this account containing the query (case-insensitive in any script, newest first). */
  search (userId, query, { chatId = null, limit = 50 } = {}) {
    const q = String(query || '').trim().toLocaleLowerCase();
    if (!q) return { messages: [] };
    const max = Math.max(1, Math.min(Number(limit) || 50, 200));
    // SQLite's LIKE folds ASCII only; a personal history is small enough to scan.
    const rows = this.store.db.prepare(`SELECT m.* FROM messages m JOIN chats c ON c.id = m.chat_id
      WHERE c.user_id = ? AND c.deleted = 0 AND m.hidden = 0 AND (? IS NULL OR c.id = ?) ORDER BY m.date DESC, m.id DESC`).iterate(userId, chatId, chatId);
    const out = [];
    for (const m of rows) {
      if (messageWords(m).toLocaleLowerCase().includes(q)) out.push(messageJson(m));
      if (out.length >= max) break;
    }
    return { messages: out };
  }

  /**
   * What the bot is told about the message an owner message replies to. The target's transcript row id goes as
   * chat.send's `replyToId`: OpenClaw then reads that row from the session and shows the agent its sender and text
   * ("Reply target of current user message", like a Discord or WebChat reply). When OpenClaw cannot do that (the
   * target is not in the transcript yet) or the owner picked a part of it, a one-line quote goes before his text.
   */
  replyContext (chatId, msg) {
    if (!(msg?.reply_to > 0)) return {};
    const target = this.store.message(chatId, msg.reply_to);
    if (!target) return {};
    const replyToId = target.oc_id || undefined;
    if (replyToId && !msg.reply_quote) return { replyToId };
    return { replyToId, preface: replyPreface(target, msg.reply_quote, this.config.timeZone) };
  }

  markRead (chatId, messageId, userId) {
    const chat = this.requireChat(chatId, userId);
    const id = Number(messageId) || 0;
    // Reading a chat also takes back "Mark as unread".
    const fields = chat.marked_unread ? { marked_unread: 0 } : {};
    if (id > chat.last_read_id) fields.last_read_id = id;
    if (Object.keys(fields).length) this.emitChat(this.store.updateChat(chat.id, fields));
  }

  /**
   * Sends the owner's message. `clientId` is the idempotency key: stored with the message (unique per chat) and
   * passed to OpenClaw as `idempotencyKey`, so a retry returns the stored message and the bot hears it once. A
   * retry that arrives while the first request is still running (the phone timed out) waits for that one.
   */
  async sendText (chatId, body, userId) {
    const chat = this.requireChat(chatId, userId);
    const cid = String(body?.clientId || '').slice(0, 64);
    if (!cid) return this.sendTextOnce(chat.id, body, userId);
    this.sendsInFlight ??= new Map();
    const key = `${chat.id}:${cid}`;
    const running = this.sendsInFlight.get(key);
    if (running) return running;
    const p = this.sendTextOnce(chat.id, body, userId).finally(() => this.sendsInFlight.delete(key));
    this.sendsInFlight.set(key, p);
    return p;
  }

  /**
   * `prompt`: what the bot gets instead of `text` (cards.js: a card answer; the app: comments on selected text, shown
   * as a short numbered list, sent to the bot as a structured request). `replyTo`: the
   * message this one answers, `{ messageId, quote? }` (or just the id), a message of the same chat. `mentions`: the
   * @-tokens in `text` (mentions.js; docs/MENTIONS.md): kept with the message, resolved for the bot when it is delivered.
   */
  async sendTextOnce (chatId, { clientId, text, attachments: fileIds = [], prompt = '', replyTo = null, mentions: rawMentions = null, clearDraft = false, draftAt = null, device = null }, userId) {
    // Telegram-origin chats are writable too: the message goes into their own OpenClaw session (the topic's or
    // the DM's), so the bot keeps that conversation's context. chat.send without `deliver` stays on the internal
    // route: OpenClaw does not send the reply to Telegram itself.
    const chat = this.requireChat(chatId, userId);
    const body = String(text ?? '');
    if (!Array.isArray(fileIds) || fileIds.length > 20) throw new BridgeError(400, 'Up to 20 attachments per message');
    const fileRows = fileIds.length ? this.requireFiles().completed(fileIds.map(String), chat.user_id) : [];
    if (!body.trim() && !fileRows.length) throw new BridgeError(400, 'Message must not be empty');
    if (body.length > 100_000 || String(prompt).length > 100_000) throw new BridgeError(413, 'Message is too long');
    const reply = parseReplyTo(replyTo);
    let mentions;
    try { mentions = mentionsForSend(this.store, chat.user_id, body, rawMentions); } catch (e) { if (e instanceof MentionError) throw new BridgeError(e.status, e.message); throw e; }
    const cid = String(clientId || '').slice(0, 64) || null;
    if (cid) {
      const existing = this.store.messageByClient(chat.id, cid);
      if (existing) {
        // Retried send: the stored message. Still waiting (or failed and this is Resend): try it again now.
        if (existing.role === 'user' && existing.delivery && !existing.hidden) await this.retryOutboxMessage(existing);
        return messageJson(this.store.message(chat.id, existing.id));
      }
    }
    if (reply && !this.store.message(chat.id, reply.messageId)) throw new BridgeError(400, 'No such message to reply to');
    // Stored and queued first, so a bot that is down or restarting loses nothing: the outbox delivers it when
    // OpenClaw is back (same idempotency key), in order with the chat's other waiting messages.
    const msg = this.store.tx(() => {
      const m = this.store.addMessage(chat.id, { role: 'user', text: body, clientId: cid, runId: cid, attachments: fileRows.map(fileJson) });
      this.outboxAdd(chat.id, m.id, cid || `${m.id}:${Date.now()}`);
      return this.store.updateMessage(chat.id, m.id, {
        delivery: 'waiting',
        ...(prompt ? { prompt: String(prompt) } : {}),
        ...(reply ? { reply_to: reply.messageId, reply_quote: reply.quote } : {}),
        ...(mentions.length ? { mentions: JSON.stringify(mentions.map(({ type, ...m }) => m)) } : {}),
      });
    });
    // feature: chats.sync.drafts
    // A text the owner sent from a composer empties that chat's draft on every device, as of when it was sent (a
    // draft typed since on another device stays). Voice notes and files alone leave the typed text, as Telegram.
    if (clearDraft && body.trim()) this.draftStore.clearOnSend(chat, changeTime(draftAt), device);
    if (mentions.length) { try { this.mentions?.recordUse(chat.user_id, chat.id, mentions); } catch (e) { this.log(`mentions: ${e.message}`); } }
    const fields = { updated_at: nowSec(), last_read_id: msg.id };
    if (!chat.title) fields.title = firstLine(body || fileRows[0]?.name, 40);
    this.store.updateChat(chat.id, fields);
    await this.pumpOutbox(chat.id, { now: true });
    const fresh = this.store.message(chat.id, msg.id);
    // A message the bot took was announced then; one still waiting (or failed) is announced now.
    if (fresh.delivery) this.emitMessage(fresh);
    this.emitChat(this.store.chatById(chat.id));
    return messageJson(fresh);
  }

  // --- outbox ---
  //
  // Every owner message goes through the `outbox` table: stored with the message, removed when OpenClaw accepts
  // it. While OpenClaw is unreachable (down, restarting, connection lost mid-send, busy) the message waits with
  // `delivery: "waiting"`; it goes again when the connection is back (`ready`), on backoff while connected, on
  // the app's own retry, and the health sweep (startOutbox) gives up after `outboxGiveUpMs`. One chat's messages
  // go strictly one after another, oldest first. The idempotency key never changes, so OpenClaw runs a message
  // once however often it is offered. Survives a gateway restart: the queue is in the database.

  outboxAdd (chatId, messageId, idemKey) {
    this.store.db.prepare('INSERT OR REPLACE INTO outbox (chat_id, message_id, idem_key, state, created_at) VALUES (?, ?, ?, \'waiting\', ?)')
      .run(chatId, messageId, idemKey, Date.now());
  }

  outboxRow (chatId, messageId) {
    return this.store.db.prepare('SELECT * FROM outbox WHERE chat_id = ? AND message_id = ?').get(chatId, messageId);
  }

  /** Starts the health sweep: due retries and give-ups even while OpenClaw stays away. */
  startOutbox ({ intervalMs = 30_000 } = {}) {
    clearInterval(this.outboxSweep);
    this.outboxSweep = setInterval(() => {
      this.activity.expire(); // a run whose end was lost stops showing "thinking…" for apps already connected too
      this.pumpAllOutbox().catch((e) => this.log(`outbox: sweep failed: ${e.message}`));
    }, intervalMs);
    this.outboxSweep.unref?.();
    return this.pumpAllOutbox();
  }

  stopOutbox () {
    clearInterval(this.outboxSweep);
    for (const t of this.outboxTimers?.values() || []) clearTimeout(t);
    this.outboxTimers?.clear();
  }

  /** Every chat with waiting messages; `now` skips their backoff (the connection just came back). */
  pumpAllOutbox ({ now = false } = {}) {
    const chats = this.store.db.prepare("SELECT DISTINCT chat_id FROM outbox WHERE state = 'waiting'").all();
    return Promise.all(chats.map((r) => this.pumpOutbox(r.chat_id, { now })));
  }

  /** Delivers a chat's waiting messages in order until one has to wait. One pump per chat at a time. */
  pumpOutbox (chatId, { now = false } = {}) {
    this.outboxPumps ??= new Map();
    const running = this.outboxPumps.get(chatId);
    if (running) {
      running.again = true;
      running.force ||= now;
      return running.promise;
    }
    const state = { again: false, force: now };
    state.promise = (async () => {
      try {
        do {
          state.again = false;
          await this.drainOutbox(chatId, state);
        } while (state.again);
      } catch (e) {
        this.log(`outbox: chat ${chatId}: ${e.message}`);
      } finally {
        this.outboxPumps.delete(chatId);
      }
    })();
    this.outboxPumps.set(chatId, state);
    return state.promise;
  }

  async drainOutbox (chatId, state) {
    const db = this.store.db;
    for (;;) {
      const head = db.prepare("SELECT * FROM outbox WHERE chat_id = ? AND state = 'waiting' ORDER BY created_at, message_id LIMIT 1").get(chatId);
      if (!head) return;
      const chat = this.store.chatById(chatId);
      const msg = this.store.message(chatId, head.message_id);
      if (!chat || !msg || msg.hidden) {
        // Chat or message deleted while waiting: the owner no longer wants it sent.
        db.prepare('DELETE FROM outbox WHERE chat_id = ? AND message_id = ?').run(chatId, head.message_id);
        continue;
      }
      if (Date.now() - head.created_at >= this.config.outboxGiveUpMs) {
        this.giveUpOutbox(chatId, head);
        continue;
      }
      if (!this.connected) return; // the `ready` hook (or the sweep) brings it back here
      if (!state.force && head.next_at > Date.now()) {
        this.scheduleOutbox(chatId, head.next_at);
        return;
      }
      state.force = false;
      const r = await this.deliverOutbox(chat, msg, head);
      if (r === 'retry') {
        this.scheduleOutbox(chatId, this.outboxRow(chatId, msg.id)?.next_at ?? Date.now() + 2000);
        return;
      }
    }
  }

  scheduleOutbox (chatId, at) {
    this.outboxTimers ??= new Map();
    clearTimeout(this.outboxTimers.get(chatId));
    const t = setTimeout(() => {
      this.outboxTimers.delete(chatId);
      this.pumpOutbox(chatId);
    }, Math.max(0, at - Date.now()));
    t.unref?.();
    this.outboxTimers.set(chatId, t);
  }

  /**
   * The context block for an owner message's @-mentions (mentions.js): looked up on the first attempt and kept with
   * the message, so every retry hands the bot the same block. Without the lookup service (or when it fails) a short
   * block with the ids and links only.
   */
  async mentionContext (chat, msg) {
    if (!msg.mentions) return '';
    if (msg.mention_context) return msg.mention_context;
    let list = [];
    try { list = JSON.parse(msg.mentions); } catch { return ''; }
    if (!list.length) return '';
    let block = '';
    try {
      block = this.mentions ? await this.mentions.contextBlock(chat.user_id, list) : '';
    } catch (e) {
      this.log(`mentions: chat ${chat.id} message ${msg.id}: ${e.message}`);
    }
    if (!block) block = bareMentionBlock(list);
    this.store.updateMessage(chat.id, msg.id, { mention_context: block });
    return block;
  }

  /** One attempt at handing a stored owner message to OpenClaw: 'sent', 'retry' (transient) or 'failed'. */
  async deliverOutbox (chat, msg, head) {
    const atts = JSON.parse(msg.attachments || '[]');
    try {
      let live = await this.ensureSession(chat, null, firstLine(msg.text || atts[0]?.name, 40));
      if (this.mirror) live = await this.mirror.attach(live, this);
      await this.subscribe(live);
      const fileRows = atts.length ? this.requireFiles().completed(atts.map((a) => String(a.fileId)), chat.user_id) : [];
      let { message: prompt, attachments: inline } = this.promptWithFiles(msg.prompt || msg.text, fileRows);
      const mentionBlock = await this.mentionContext(chat, msg);
      if (mentionBlock) prompt = `${prompt}\n\n${mentionBlock}`;
      const ctx = this.store.chatById(chat.id) || live;
      const meetingContext = ctx.meeting_context || '';
      const reply = this.replyContext(chat.id, msg);
      if (reply.preface) prompt = `${reply.preface}\n\n${prompt}`;
      if (meetingContext) prompt = withContext(meetingContext, prompt);
      if (ctx.seed_context) {
        // The first reply in a chat opened from the bot's own notification: the bot learns what it is replying to.
        prompt = `[Context: earlier you sent the owner this notification in Suslik; this chat was opened from it and he is replying.]\n${ctx.seed_context}\n\n[His reply:]\n${prompt}`;
      }
      const params = { sessionKey: live.session_key, agentId: this.agentId, message: prompt, idempotencyKey: head.idem_key };
      if (inline.length) params.attachments = inline;
      if (reply.replyToId) params.replyToId = reply.replyToId;
      this.mirror?.noteAppRun(chat.id, params.idempotencyKey);
      const r = await this.oc.request('chat.send', params, { timeoutMs: 120_000 });
      this.mirror?.noteAppRun(chat.id, r?.runId);
      const sent = this.store.tx(() => {
        this.store.db.prepare('DELETE FROM outbox WHERE chat_id = ? AND message_id = ?').run(chat.id, msg.id);
        // In the session's history now: later turns have the context there.
        const clear = {};
        if (meetingContext) clear.meeting_context = '';
        if (ctx.seed_context) clear.seed_context = '';
        if (Object.keys(clear).length) this.store.updateChat(chat.id, clear);
        const fields = { delivery: '', delivery_error: '' };
        if (r?.runId && r.runId !== msg.run_id) fields.run_id = r.runId;
        return this.store.updateMessage(chat.id, msg.id, fields);
      });
      if (head.attempts > 0) this.log(`outbox: chat ${chat.id} message ${msg.id} delivered after ${head.attempts} failed attempt(s)`);
      this.emitMessage(sent);
      // The Telegram copy only of what the bot actually got.
      this.mirror?.userMessage(this.store.chatById(chat.id) || live, sent);
      return 'sent';
    } catch (e) {
      const code = e?.code || e?.status || 'error';
      if (isTransientSendError(e)) {
        const attempts = head.attempts + 1;
        this.store.db.prepare('UPDATE outbox SET attempts = ?, next_at = ?, last_error = ? WHERE chat_id = ? AND message_id = ?')
          .run(attempts, Date.now() + outboxDelayMs(attempts, e?.retryAfterMs), String(code), chat.id, msg.id);
        this.log(`outbox: chat ${chat.id} message ${msg.id} attempt ${attempts} failed (${code}), waiting for the bot`);
        return 'retry';
      }
      this.log(`outbox: chat ${chat.id} message ${msg.id} refused (${code})`);
      const status = e instanceof BridgeError || Number.isInteger(e?.status) ? e.status : 502;
      this.failOutbox(chat.id, [head], { status, error: `The bot did not take the message: ${e?.message || 'error'}` });
      return 'failed';
    }
  }

  /** Waited too long: this message and the chat's later waiting ones fail (none goes ahead without it). */
  giveUpOutbox (chatId, head) {
    const rows = this.store.db.prepare("SELECT * FROM outbox WHERE chat_id = ? AND state = 'waiting' AND (created_at > ? OR (created_at = ? AND message_id >= ?))")
      .all(chatId, head.created_at, head.created_at, head.message_id);
    const minutes = Math.max(1, Math.round(this.config.outboxGiveUpMs / 60_000));
    this.log(`outbox: chat ${chatId}: gave up on ${rows.length} message(s) after ${minutes} min`);
    this.failOutbox(chatId, rows, { status: 503, error: `The bot was not reachable for ${minutes} minutes, so this message was not delivered` });
  }

  failOutbox (chatId, rows, err) {
    const failed = this.store.tx(() => rows.map((row) => {
      this.store.db.prepare("UPDATE outbox SET state = 'failed', last_error = ? WHERE chat_id = ? AND message_id = ?").run(String(err.status), chatId, row.message_id);
      return this.store.updateMessage(chatId, row.message_id, { delivery: 'failed', delivery_error: JSON.stringify(err) });
    }));
    for (const m of failed) if (m) this.emitMessage(m);
  }

  /** The app sent a stored message again (its retry, or Resend after a failure): back in the queue, tried now. */
  async retryOutboxMessage (msg) {
    const row = this.outboxRow(msg.chat_id, msg.id);
    if (!row) {
      // Not queued (an older row): nothing to resend, it counts as delivered.
      this.store.updateMessage(msg.chat_id, msg.id, { delivery: '', delivery_error: '' });
      return;
    }
    if (row.state === 'failed') {
      // Resend: a fresh give-up clock and its place behind what is already waiting; the same idempotency key.
      const m = this.store.tx(() => {
        this.store.db.prepare("UPDATE outbox SET state = 'waiting', created_at = ?, attempts = 0, next_at = 0, last_error = '' WHERE chat_id = ? AND message_id = ?")
          .run(Date.now(), msg.chat_id, msg.id);
        return this.store.updateMessage(msg.chat_id, msg.id, { delivery: 'waiting', delivery_error: '' });
      });
      this.emitMessage(m);
    }
    await this.pumpOutbox(msg.chat_id, { now: true });
  }

  /** OpenClaw's transcript has a queued message (it took it, the answer got lost): it is delivered. */
  outboxDelivered (chat, msg) {
    if (!msg.delivery) return msg;
    // No transaction of its own: this runs inside syncChat's.
    this.store.db.prepare('DELETE FROM outbox WHERE chat_id = ? AND message_id = ?').run(chat.id, msg.id);
    const fresh = this.store.updateMessage(chat.id, msg.id, { delivery: '', delivery_error: '' });
    this.emitMessage(fresh);
    this.mirror?.userMessage(chat, fresh);
    return fresh;
  }
}
