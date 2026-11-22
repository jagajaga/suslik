// SPDX-License-Identifier: AGPL-3.0-only

// Interactive cards: buttons, a single choice, a checklist, a short form or a confirmation the bot attaches to a
// reply (docs/API.md "Interactive cards").
//
// - The bot decides: its `suslik_card` tool (OpenClaw plugin suslik-cards) posts the card to the bot listener while
//   the run is going; the card waits (message_id NULL) until the run ends and is then attached to the run's last
//   reply bubble (messages.card holds the JSON the app sees, the cards table is the truth).
// - The owner answers once, in the app (POST .../cards/:id/answer) or in the Telegram topic (callback data
//   `sk:<id>:<op>`, forwarded by the plugin). The first answer wins (UPDATE … WHERE state = 'open'); it becomes an
//   owner message with a short text (the summary) and a structured prompt for the bot, sent through the outbox with
//   the card's own client id, so one card makes at most one answer message whatever is retried.
// - Both copies freeze: the bot message's card gets the answer; the Telegram card message loses its buttons.
import crypto from 'node:crypto';
import { BridgeError } from './bridge.js';
import { escapeHtml } from './telegram-format.js';

export class CardError extends BridgeError {}

export const CARDS_SCHEMA = `
CREATE TABLE IF NOT EXISTS cards (
  id TEXT PRIMARY KEY,
  chat_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  message_id INTEGER,                      -- the bot message it is attached to (NULL while the run goes on)
  run_id TEXT,
  tool_call_id TEXT,
  spec TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open',      -- open | answered
  answer TEXT NOT NULL DEFAULT '',
  answer_client_id TEXT,
  answer_message_id INTEGER,
  draft TEXT NOT NULL DEFAULT '',          -- Telegram checklist toggles (JSON array of item ids)
  tg_message_id INTEGER,                   -- the card's own message in the Telegram topic (-1 while posting)
  created_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS cards_tool ON cards(chat_id, tool_call_id) WHERE tool_call_id IS NOT NULL;
`;

const KINDS = ['buttons', 'choice', 'checklist', 'form', 'confirm'];
const FIELD_TYPES = ['text', 'number', 'date', 'time', 'datetime', 'toggle'];
const STYLES = ['default', 'primary', 'danger'];
const ID_RE = /^[A-Za-z0-9._:@-]{1,64}$/;
export const LIMITS = { title: 120, text: 600, label: 64, detail: 200, meta: 24, buttons: 8, choice: 12, items: 90, fields: 8, value: 2000, edited: 4096 };
const DEFAULT_SUBMIT = { choice: 'Choose', checklist: 'Submit', form: 'Send', confirm: 'Confirm' };
const LANG_RE = /^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*$/;

// The words the gateway adds to a card itself (the answer line, the Telegram copy's count, default labels), in the
// card's own language: "✓ Набросать 4 of 24" mixed English into a Russian card. English for any
// language without its own words here.
const WORDS = {
  en: { of: 'of', selected: (n, total) => `${n} of ${total} selected`, all: 'All', none: 'None', cancel: 'Cancel', edited: 'edited',
    submit: DEFAULT_SUBMIT },
  ru: { of: 'из', selected: (n, total) => `Выбрано ${n} из ${total}`, all: 'Все', none: 'Ничего', cancel: 'Отмена', edited: 'изменено',
    submit: { choice: 'Выбрать', checklist: 'Готово', form: 'Отправить', confirm: 'Подтвердить' } },
};

const letters = (s, re) => (String(s || '').match(re) || []).length;

/**
 * The card's language: its `lang` when the bot gave one ("ru", "en-GB" → "en"), else Russian when the bot's own words
 * on it (title, text, the action labels) are mostly Cyrillic. Item and option labels count only when those have no
 * letters: they are often the data (email subjects, names), not the bot speaking.
 */
export function cardLang (card) {
  if (card.lang) return String(card.lang).toLowerCase().split(/[-_]/)[0];
  const count = (parts) => {
    const s = parts.filter(Boolean).join(' ');
    return { cyr: letters(s, /[\u0400-\u04FF]/g), lat: letters(s, /[A-Za-z]/g) };
  };
  let n = count([card.title, card.text, card.submit, card.cancel]);
  if (!n.cyr && !n.lat) n = count([...(card.items || []).map((i) => i.label), ...(card.options || []).map((o) => o.label)]);
  return n.cyr > n.lat ? 'ru' : 'en';
}

const words = (card) => WORDS[cardLang(card)] || WORDS.en;

const bad = (msg) => new CardError(400, msg);
const nowSec = () => Math.floor(Date.now() / 1000);

function str (v, name, max, { required = false } = {}) {
  if (v == null || v === '') {
    if (required) throw bad(`${name} is required`);
    return undefined;
  }
  if (typeof v !== 'string' && typeof v !== 'number') throw bad(`${name} must be a string`);
  const s = String(v).replace(/\s+/g, ' ').trim();
  if (!s && required) throw bad(`${name} is required`);
  if (s.length > max) throw bad(`${name} is longer than ${max} characters`);
  return s || undefined;
}

function ids (list, what) {
  const seen = new Set();
  for (const x of list) {
    if (!ID_RE.test(x.id)) throw bad(`${what} id "${String(x.id).slice(0, 70)}" must be 1-64 characters of A-Z a-z 0-9 . _ : @ -`);
    if (seen.has(x.id)) throw bad(`${what} id "${x.id}" is used twice`);
    seen.add(x.id);
  }
}

const isUrl = (u) => { try { const p = new URL(u); return p.protocol === 'https:' || p.protocol === 'http:' || p.protocol === 'suslik:'; } catch { return false; } };

/** The bot's card, checked and reduced to the documented shape. Errors are written for the bot to fix its call. */
export function normalizeCard (input) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw bad('card must be an object');
  const kind = String(input.kind || '').toLowerCase();
  if (!KINDS.includes(kind)) throw bad(`kind must be one of ${KINDS.join(', ')}`);
  const card = { kind, title: str(input.title, 'title', LIMITS.title, { required: true }) };
  const text = input.text == null ? undefined : String(input.text).trim();
  if (text && text.length > LIMITS.text) throw bad(`text is longer than ${LIMITS.text} characters`);
  if (text) card.text = text;
  card.danger = !!input.danger;

  if (kind === 'buttons' || kind === 'choice') {
    const raw = Array.isArray(input.options) ? input.options : [];
    const max = kind === 'buttons' ? LIMITS.buttons : LIMITS.choice;
    const min = kind === 'buttons' ? 1 : 2;
    if (raw.length < min || raw.length > max) throw bad(`${kind} needs ${min}-${max} options`);
    card.options = raw.map((o, i) => {
      const opt = typeof o === 'string' ? { label: o } : (o || {});
      const label = str(opt.label, `options[${i}].label`, LIMITS.label, { required: true });
      const out = { id: String(opt.id ?? opt.value ?? `o${i + 1}`), label, style: STYLES.includes(opt.style) ? opt.style : 'default' };
      const description = str(opt.description, `options[${i}].description`, LIMITS.detail);
      if (description) out.description = description;
      if (opt.url != null && opt.url !== '') {
        if (kind !== 'buttons') throw bad('link options (url) are only for kind buttons');
        if (!isUrl(String(opt.url))) throw bad(`options[${i}].url must be an http(s) or suslik:// link`);
        out.url = String(opt.url);
      }
      return out;
    });
    ids(card.options, 'option');
    if (!card.options.some((o) => !o.url)) throw bad('at least one option must be an answer (not only links)');
  }
  if (kind === 'checklist') {
    const raw = Array.isArray(input.items) ? input.items : [];
    if (raw.length < 1 || raw.length > LIMITS.items) throw bad(`checklist needs 1-${LIMITS.items} items`);
    card.items = raw.map((it, i) => {
      const x = typeof it === 'string' ? { label: it } : (it || {});
      const out = { id: String(x.id ?? `i${i + 1}`), label: str(x.label, `items[${i}].label`, LIMITS.label * 2, { required: true }), checked: !!x.checked };
      const detail = str(x.detail, `items[${i}].detail`, LIMITS.detail);
      if (detail) out.detail = detail;
      const meta = str(x.meta, `items[${i}].meta`, LIMITS.meta);
      if (meta) out.meta = meta;
      return out;
    });
    ids(card.items, 'item');
    const n = card.items.length;
    const minSelect = input.minSelect == null ? 0 : Number(input.minSelect);
    const maxSelect = input.maxSelect == null ? n : Number(input.maxSelect);
    if (!Number.isInteger(minSelect) || !Number.isInteger(maxSelect) || minSelect < 0 || maxSelect < 1 || minSelect > maxSelect || minSelect > n) {
      throw bad('minSelect/maxSelect must be whole numbers with 0 <= minSelect <= maxSelect');
    }
    if (minSelect) card.minSelect = minSelect;
    if (maxSelect < n) card.maxSelect = maxSelect;
  }
  if (kind === 'form') {
    const raw = Array.isArray(input.fields) ? input.fields : [];
    if (raw.length < 1 || raw.length > LIMITS.fields) throw bad(`form needs 1-${LIMITS.fields} fields`);
    card.fields = raw.map((f, i) => {
      const x = f || {};
      const type = String(x.type || 'text').toLowerCase();
      if (!FIELD_TYPES.includes(type)) throw bad(`fields[${i}].type must be one of ${FIELD_TYPES.join(', ')}`);
      const out = { id: String(x.id ?? `f${i + 1}`), type, label: str(x.label, `fields[${i}].label`, LIMITS.label, { required: true }), required: !!x.required, multiline: type === 'text' && !!x.multiline };
      const placeholder = str(x.placeholder, `fields[${i}].placeholder`, LIMITS.label);
      if (placeholder) out.placeholder = placeholder;
      if (type === 'number') {
        for (const k of ['min', 'max', 'step']) if (x[k] != null) { if (!Number.isFinite(Number(x[k]))) throw bad(`fields[${i}].${k} must be a number`); out[k] = Number(x[k]); }
      }
      if (x.value != null && x.value !== '') out.value = fieldValue(out, x.value, `fields[${i}].value`);
      return out;
    });
    ids(card.fields, 'field');
  }
  if (input.lang != null && input.lang !== '') {
    if (typeof input.lang !== 'string' || !LANG_RE.test(input.lang)) throw bad('lang must be a language code such as "ru" or "en"');
    card.lang = input.lang.toLowerCase().replace('_', '-');
  }
  if (kind !== 'buttons') {
    card.submit = str(input.submit, 'submit', LIMITS.label) || words(card).submit[kind];
  }
  if (kind === 'confirm' || (kind === 'form' && input.cancel)) {
    card.cancel = str(input.cancel, 'cancel', LIMITS.label) || words(card).cancel;
  }
  return card;
}

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const TIME_RE = /^([01]\d|2[0-3]):[0-5]\d$/;
const DT_RE = /^\d{4}-\d{2}-\d{2}T([01]\d|2[0-3]):[0-5]\d$/;

/** A field value in its documented type (throws for one that does not fit). */
export function fieldValue (field, v, name = field.id) {
  switch (field.type) {
    case 'toggle':
      if (typeof v === 'boolean') return v;
      if (v === 'true' || v === 'false') return v === 'true';
      throw bad(`${name} must be true or false`);
    case 'number': {
      const n = typeof v === 'number' ? v : Number(String(v).trim());
      if (!Number.isFinite(n) || String(v).trim() === '') throw bad(`${name} must be a number`);
      if (field.min != null && n < field.min) throw bad(`${name} must be at least ${field.min}`);
      if (field.max != null && n > field.max) throw bad(`${name} must be at most ${field.max}`);
      return n;
    }
    case 'date': if (DATE_RE.test(String(v))) return String(v); throw bad(`${name} must be YYYY-MM-DD`);
    case 'time': if (TIME_RE.test(String(v))) return String(v); throw bad(`${name} must be HH:MM`);
    case 'datetime': if (DT_RE.test(String(v))) return String(v); throw bad(`${name} must be YYYY-MM-DDTHH:MM`);
    default: {
      const s = String(v);
      if (s.length > LIMITS.value) throw bad(`${name} is too long`);
      return s;
    }
  }
}

/** An answer the card allows, in its stored shape (without summary/at/via). */
export function validateAnswer (card, body = {}) {
  const action = String(body.action || '');
  if (action === 'cancel') {
    if (!card.cancel) throw bad('This card has no cancel');
    return { action };
  }
  if (action === 'option') {
    if (card.kind !== 'buttons' && card.kind !== 'choice') throw bad('This card has no options');
    const opt = card.options.find((o) => o.id === String(body.option));
    if (!opt || opt.url) throw bad('Unknown option');
    const out = { action, option: opt.id };
    // A buttons card's text (a draft reply) as the owner edited it in the app before tapping this option; kept only
    // when it differs from what the card showed.
    if (body.text != null) {
      if (card.kind !== 'buttons' || !card.text) throw bad('This card has no text to edit');
      const text = String(body.text).trim();
      if (!text) throw bad('The edited text is empty');
      if (text.length > LIMITS.edited) throw bad(`The edited text is longer than ${LIMITS.edited} characters`);
      if (text !== card.text) out.text = text;
    }
    return out;
  }
  if (action !== 'submit') throw bad('action must be option, submit or cancel');
  if (card.kind === 'buttons') throw bad('Buttons are answered with an option');
  if (card.kind === 'choice') {
    // A radio list may also be sent as submit + option.
    const opt = card.options.find((o) => o.id === String(body.option));
    if (!opt) throw bad('Pick one of the options');
    return { action: 'option', option: opt.id };
  }
  if (card.kind === 'checklist') {
    if (!Array.isArray(body.selected)) throw bad('selected must be a list of item ids');
    const known = new Set(card.items.map((i) => i.id));
    const sel = [...new Set(body.selected.map(String))];
    if (sel.some((id) => !known.has(id))) throw bad('Unknown item');
    const min = card.minSelect ?? 0;
    const max = card.maxSelect ?? card.items.length;
    if (sel.length < min || sel.length > max) throw bad(min === max ? `Pick ${min}` : `Pick ${min}-${max}`);
    // In the card's order.
    return { action, selected: card.items.filter((i) => sel.includes(i.id)).map((i) => i.id) };
  }
  if (card.kind === 'form') {
    const given = body.values && typeof body.values === 'object' ? body.values : {};
    const values = {};
    for (const f of card.fields) {
      const v = given[f.id];
      if (v == null || v === '') {
        if (f.type === 'toggle') { values[f.id] = f.value ?? false; continue; }
        if (f.required) throw bad(`${f.label} is required`);
        continue;
      }
      values[f.id] = fieldValue(f, v, f.label);
    }
    return { action, values };
  }
  return { action }; // confirm
}

/**
 * The owner's answer bubble: "Yes", "✓ Archive 12 of 40", "✓ Send", "✕ Cancel"; in the card's language ("✓ Набросать
 * 4 из 24"). Only words for people: the bot reads the answer from the JSON line of answerPrompt.
 */
export function answerSummary (card, a) {
  if (a.action === 'cancel') return `✕ ${card.cancel}`;
  if (a.action === 'option') {
    const label = card.options.find((o) => o.id === a.option)?.label || a.option;
    return a.text ? `${label} · ${words(card).edited}` : label;
  }
  if (card.kind === 'checklist') return `✓ ${card.submit} ${a.selected.length} ${words(card).of} ${card.items.length}`;
  return `✓ ${card.submit}`;
}

/** What the bot receives: the summary line, then the structured answer. */
export function answerPrompt (id, card, a) {
  const j = { card: id, kind: card.kind, title: card.title, action: a.action };
  if (a.option != null) {
    j.option = a.option;
    j.label = card.options.find((o) => o.id === a.option)?.label;
  }
  if (a.selected) {
    j.selected = a.selected;
    j.count = a.selected.length;
    j.total = card.items.length;
  }
  if (a.values) j.values = a.values;
  if (a.text) j.text = a.text;
  return `[Suslik card answer] ${answerSummary(card, a)}\n${JSON.stringify(j)}`;
}

/** The card as the app sees it (Message.card). */
export function cardView (row) {
  const spec = JSON.parse(row.spec);
  const view = { id: row.id, ...spec, state: row.state };
  if (row.answer) view.answer = JSON.parse(row.answer);
  return view;
}

// --- Telegram ---

const cut = (s, n) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);
const fmtValue = (f, v) => (f.type === 'toggle' ? (v ? 'on' : 'off') : v == null || v === '' ? '—' : String(v));

/** The card's Telegram message: HTML text and its inline keyboard (none once answered). */
export function telegramView (id, card, { state = 'open', answer = null, draft = null } = {}) {
  const lines = [`<b>${escapeHtml(card.title)}</b>`];
  // Answered with an edited text: the text that was chosen, not the draft.
  const text = state === 'answered' && answer?.text ? answer.text : card.text;
  if (text) lines.push(escapeHtml(text));
  if (card.kind === 'choice') lines.push(card.options.map((o) => `• ${escapeHtml(o.label)}${o.description ? ` — ${escapeHtml(o.description)}` : ''}`).join('\n'));
  const values = state === 'answered' && answer?.values ? answer.values : null;
  if (card.kind === 'form') lines.push(card.fields.map((f) => `${escapeHtml(f.label)}: ${escapeHtml(fmtValue(f, values ? values[f.id] : f.value))}`).join('\n'));
  const selected = new Set(state === 'answered' ? (answer?.selected || []) : (draft || card.items?.filter((i) => i.checked).map((i) => i.id) || []));
  if (card.kind === 'checklist') lines.push(`<i>${words(card).selected(selected.size, card.items.length)}</i>`);
  if (state === 'answered' && answer) {
    lines.push(`<b>${escapeHtml(answer.summary)}</b>`);
    return { html: lines.join('\n\n'), keyboard: null };
  }
  const cb = (op) => `sk:${id}:${op}`;
  const rows = [];
  if (card.kind === 'buttons') {
    const btns = card.options.map((o, i) => (o.url ? { text: o.label, url: o.url } : { text: o.label, callback_data: cb(`o${i}`) }));
    const short = card.options.every((o) => o.label.length <= 14);
    const per = short ? Math.min(3, btns.length === 4 ? 2 : btns.length) : 1;
    for (let i = 0; i < btns.length; i += per) rows.push(btns.slice(i, i + per));
  } else if (card.kind === 'choice') {
    card.options.forEach((o, i) => rows.push([{ text: o.label, callback_data: cb(`o${i}`) }]));
  } else if (card.kind === 'checklist') {
    card.items.forEach((it, i) => rows.push([{ text: `${selected.has(it.id) ? '☑️' : '⬜'} ${cut(it.label, 48)}`, callback_data: cb(`t${i}`) }]));
    rows.push([{ text: words(card).all, callback_data: cb('a') }, { text: words(card).none, callback_data: cb('n') }]);
    rows.push([{ text: `✓ ${card.submit} (${selected.size})`, callback_data: cb('s') }]);
  } else if (card.kind === 'form') {
    rows.push([...(card.cancel ? [{ text: card.cancel, callback_data: cb('x') }] : []), { text: `✓ ${card.submit} these`, callback_data: cb('s') }]);
  } else if (card.kind === 'confirm') {
    rows.push([{ text: card.cancel, callback_data: cb('x') }, { text: `${card.danger ? '⚠️ ' : ''}${card.submit}`, callback_data: cb('s') }]);
  }
  return { html: lines.join('\n\n'), keyboard: rows };
}

/** `sk:<id>:<op>` payload (without the namespace) → { id, op, index }. */
export function parseCallback (payload) {
  const m = /^(c_[a-z0-9]{6,24}):([oatnsx])(\d{0,3})$/.exec(String(payload || '').trim());
  if (!m) return null;
  return { id: m[1], op: m[2], index: m[3] === '' ? null : Number(m[3]) };
}

export class Cards {
  /**
   * @param bridge the Bridge (messages, sending the answer through the outbox, events)
   * @param ownerTelegramId the owner's Telegram user id (only his taps count)
   */
  constructor ({ store, bridge, ownerTelegramId = '', log = () => {}, fallbackMs = 90_000 }) {
    this.store = store;
    this.db = store.db;
    this.bridge = bridge;
    this.owner = String(ownerTelegramId || '');
    this.log = log;
    this.fallbackMs = fallbackMs;
    this.timers = new Map();
    this.db.exec(CARDS_SCHEMA);
    bridge.cards = this;
  }

  row (id) {
    return this.db.prepare('SELECT * FROM cards WHERE id = ?').get(String(id));
  }

  /**
   * A card as stored, for tools that act on the owner's answer (GET /internal/cards/:id): what the card
   * showed (`card`), whether and how it was answered (`answer` with `via`), never anything the bot wrote
   * after. The bot can make cards but cannot answer them, so a tool can trust an answer read from here.
   */
  lookup (id) {
    const c = this.row(id);
    if (!c) return null;
    return { id: c.id, chatId: c.chat_id, state: c.state, card: JSON.parse(c.spec), answer: c.answer ? JSON.parse(c.answer) : null, createdAt: c.created_at };
  }

  /**
   * The bot's tool call: a card for the run going on in that session's chat. A job that made a chat with a
   * notification (POST /internal/notify with chat.open) may name it by `chatId` instead: its session key changes
   * once if the chat had to wait for its OpenClaw session.
   */
  create ({ sessionKey, chatId = null, toolCallId = null, card: input }) {
    const key = String(sessionKey || '');
    const chat = chatId != null && !key
      ? this.store.chatById(Number(chatId))
      : this.store.chatByKey(key) || this.db.prepare('SELECT * FROM chats WHERE lower(session_key) = lower(?) AND deleted = 0').get(key);
    if (!chat || chat.deleted) throw new CardError(404, 'Cards only work in Suslik app chats; ask in plain text here.');
    if (chat.origin !== 'app') throw new CardError(409, 'This chat is read-only in Suslik; ask in plain text here.');
    const card = normalizeCard(input);
    const tc = toolCallId ? String(toolCallId).slice(0, 128) : null;
    if (tc) {
      const same = this.db.prepare('SELECT * FROM cards WHERE chat_id = ? AND tool_call_id = ?').get(chat.id, tc);
      if (same) return { id: same.id, created: false };
    }
    const runId = this.bridge.activeRun(chat.id);
    const id = `c_${crypto.randomBytes(8).toString('hex').slice(0, 12)}`;
    this.db.prepare('INSERT INTO cards (id, chat_id, user_id, run_id, tool_call_id, spec, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)')
      .run(id, chat.id, chat.user_id, runId, tc, JSON.stringify(card), nowSec());
    // No run seen (or it never ends): attached on its own after a while.
    const t = setTimeout(() => { this.timers.delete(id); this.attachPending(chat.id, null, { force: true }); }, runId ? this.fallbackMs : 3000);
    t.unref?.();
    this.timers.set(id, t);
    this.log(`cards: ${id} ${card.kind} for chat ${chat.id}${runId ? '' : ' (no run)'}`);
    return { id, created: true };
  }

  /**
   * A notification's card (inbox.js): on the chat's first (bot) message at once, no run to wait for. Once per
   * notification and chat. `card` is already in its stored shape (checked when the notification came in).
   * Returns the card id.
   */
  attachToMessage (chat, messageId, card, ref) {
    const tc = `inbox:${ref}`;
    const same = this.db.prepare('SELECT id FROM cards WHERE chat_id = ? AND tool_call_id = ?').get(chat.id, tc);
    if (same) return same.id;
    const id = `c_${crypto.randomBytes(8).toString('hex').slice(0, 12)}`;
    this.db.prepare('INSERT INTO cards (id, chat_id, user_id, message_id, tool_call_id, spec, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)')
      .run(id, chat.id, chat.user_id, messageId, tc, JSON.stringify(card), nowSec());
    this.refresh(id);
    this.log(`cards: ${id} ${card.kind} with notification ${ref} in chat ${chat.id}`);
    return id;
  }

  /** A run ended: its waiting cards go onto its last reply (a card-only message when it wrote none). */
  attachPending (chatId, runId, { force = false } = {}) {
    const pending = this.db.prepare('SELECT * FROM cards WHERE chat_id = ? AND message_id IS NULL ORDER BY created_at, rowid').all(chatId)
      .filter((c) => force || !c.run_id || c.run_id === runId);
    for (const c of pending) {
      clearTimeout(this.timers.get(c.id));
      this.timers.delete(c.id);
      const run = c.run_id || runId;
      let target = run ? this.db.prepare(`SELECT * FROM messages WHERE chat_id = ? AND role = 'assistant' AND run_id = ? AND hidden = 0 AND streaming = 0
        AND (card IS NULL OR card = '') ORDER BY id DESC LIMIT 1`).get(chatId, run) : null;
      if (!target) {
        const spec = JSON.parse(c.spec);
        target = this.store.addMessage(chatId, { role: 'assistant', text: spec.title, runId: run });
      }
      this.db.prepare('UPDATE cards SET message_id = ? WHERE id = ?').run(target.id, c.id);
      this.refresh(c.id);
      this.bridge.mirror?.cardAttached?.(chatId, c.id);
    }
  }

  /** messages.card follows the card; the message is announced again. */
  refresh (id) {
    const c = this.row(id);
    if (!c?.message_id) return;
    const msg = this.store.updateMessage(c.chat_id, c.message_id, { card: JSON.stringify(cardView(c)) });
    if (msg) this.bridge.emitMessage(msg);
  }

  /** The app's answer. */
  async answer (chatId, cardId, body, userId) {
    const chat = this.bridge.requireChat(chatId, userId);
    const c = this.row(cardId);
    if (!c || c.chat_id !== chat.id || c.message_id == null) throw new CardError(404, 'No such card');
    const clientId = String(body?.clientId || '').slice(0, 64) || null;
    return this.settle(c, body, { via: 'app', clientId });
  }

  async settle (c, body, { via, clientId = null }) {
    const card = JSON.parse(c.spec);
    if (c.state !== 'open') {
      if (clientId && c.answer_client_id === clientId) return this.result(c.id);
      throw Object.assign(new CardError(409, 'Already answered'), { card: cardView(c) });
    }
    const a = validateAnswer(card, body);
    a.summary = answerSummary(card, a);
    a.at = nowSec();
    a.via = via;
    const won = this.db.prepare("UPDATE cards SET state = 'answered', answer = ?, answer_client_id = ? WHERE id = ? AND state = 'open'")
      .run(JSON.stringify(a), clientId, c.id).changes > 0;
    if (!won) return this.settle(this.row(c.id), body, { via, clientId });
    this.refresh(c.id);
    this.bridge.mirror?.cardChanged?.(c.chat_id, c.id);
    // One answer message per card, whatever is retried: its client id is the card's.
    const message = await this.bridge.sendText(c.chat_id, { clientId: `card-${c.id}`, text: a.summary, prompt: answerPrompt(c.id, card, a) }, c.user_id);
    this.db.prepare('UPDATE cards SET answer_message_id = ? WHERE id = ?').run(message.id, c.id);
    return { card: cardView(this.row(c.id)), message };
  }

  result (id) {
    const c = this.row(id);
    const m = c.answer_message_id != null ? this.store.message(c.chat_id, c.answer_message_id) : this.store.messageByClient(c.chat_id, `card-${c.id}`);
    return { card: cardView(c), message: m ? this.bridge.messageView(m) : null };
  }

  /** A tap on the card's Telegram copy (plugin → /internal/cards/telegram). Returns a short note for the tapper. */
  async telegram ({ payload, senderId, authorized = false }) {
    const p = parseCallback(payload);
    if (!p) return { ok: false, text: 'Unknown button' };
    if (!authorized || !this.owner || String(senderId) !== this.owner) return { ok: false, text: 'Only the owner can answer' };
    const c = this.row(p.id);
    if (!c) return { ok: false, text: 'This card is gone' };
    if (c.state !== 'open') {
      this.bridge.mirror?.cardChanged?.(c.chat_id, c.id);
      return { ok: true, text: 'Already answered' };
    }
    const card = JSON.parse(c.spec);
    const draft = () => (c.draft ? JSON.parse(c.draft) : card.items.filter((i) => i.checked).map((i) => i.id));
    const setDraft = (list) => {
      this.db.prepare('UPDATE cards SET draft = ? WHERE id = ?').run(JSON.stringify(card.items.filter((i) => list.includes(i.id)).map((i) => i.id)), c.id);
      this.bridge.mirror?.cardChanged?.(c.chat_id, c.id);
      return { ok: true };
    };
    try {
      switch (p.op) {
        case 'o': {
          const opt = card.options?.[p.index];
          if (!opt) return { ok: false, text: 'Unknown option' };
          await this.settle(c, { action: 'option', option: opt.id }, { via: 'telegram' });
          return { ok: true };
        }
        case 't': {
          if (card.kind !== 'checklist' || !card.items[p.index]) return { ok: false, text: 'Unknown item' };
          const id = card.items[p.index].id;
          const cur = draft();
          return setDraft(cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]);
        }
        case 'a': return card.kind === 'checklist' ? setDraft(card.items.map((i) => i.id)) : { ok: false };
        case 'n': return card.kind === 'checklist' ? setDraft([]) : { ok: false };
        case 's': {
          const body = card.kind === 'checklist' ? { action: 'submit', selected: draft() }
            : card.kind === 'form' ? { action: 'submit', values: Object.fromEntries(card.fields.filter((f) => f.value != null).map((f) => [f.id, f.value])) }
              : { action: 'submit' };
          await this.settle(c, body, { via: 'telegram' });
          return { ok: true };
        }
        case 'x':
          await this.settle(c, { action: 'cancel' }, { via: 'telegram' });
          return { ok: true };
        default: return { ok: false };
      }
    } catch (e) {
      if (e instanceof CardError) return { ok: false, text: e.status === 409 ? 'Already answered' : e.message };
      throw e;
    }
  }
}
