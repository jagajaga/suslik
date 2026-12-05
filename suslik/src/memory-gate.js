// SPDX-License-Identifier: AGPL-3.0-only

// The gate on the bot's writes to the owner's memory (the graph's `add_memory`; docs/MEMORY.md "Writing to memory").
// The suslik-cards plugin's before_tool_call hook claims every such call here before it runs, and blocks it unless
// this says yes. The rules were the suslik-memory skill's text alone, and a skill's text did not stop the bot from
// saving sensitive facts without asking, so they are code now:
//
// 1. Every saved fact names its source (`source_description`: his message in this chat and its date, or the record).
// 2. A fact he approved goes in: a card in this chat, answered with its save option (id `save` / `save:…`: structure,
//    never words, as for send cards), whose text (as he edited it, else as shown) contains every line saved. Each
//    approved line is saved once, within APPROVAL_TTL_S of his answer.
// 3. Anything else goes in only when the model judges it not sensitive (residence or citizenship, health, money or
//    taxes, plans, relationships, legal matters). The judgement is the model's, given those category names only
//    (docs/NO_VOCABULARIES.md). No answer, a refused call or no model means sensitive: the bot must ask him first.
import crypto from 'node:crypto';
import { claudeMessages, hasClaude } from './claude.js';
import { OWNER_ID } from './auth.js';

export const MEMORY_SAVES_SCHEMA = `
CREATE TABLE IF NOT EXISTS memory_saves (
  card_id TEXT NOT NULL,
  line TEXT NOT NULL,                      -- sha256 of the normalised line
  at INTEGER NOT NULL,
  PRIMARY KEY (card_id, line)
);
`;

/** OpenClaw's names for the tools that write the owner's memory: `<mcp server>__<tool>`. */
export const WRITE_TOOLS = new Set(['graphiti__add_memory']);
export const APPROVAL_TTL_S = 24 * 3600;
const SAVE_ID_RE = /^save(?:$|[:_.-])/i;
const MIN_SOURCE = 3;

export const SENSITIVE_SYSTEM = `You check one note before an assistant saves it to its owner's long-term memory. Answer whether it states anything about the owner or another person in any of these categories: residence, immigration or citizenship; health; money, income, debts or taxes; plans or intentions (moving, leaving, quitting, buying); relationships, family or intimate life; legal matters. A plain fact outside them (a booked restaurant, a colleague's job title, a favourite film) is not sensitive. When unsure, answer sensitive.`;
const SENSITIVE_SCHEMA = { type: 'object', additionalProperties: false, properties: { sensitive: { type: 'boolean' } }, required: ['sensitive'] };

const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
const lineHash = (s) => crypto.createHash('sha256').update(norm(s)).digest('hex');
const nowSec = () => Math.floor(Date.now() / 1000);

/** The lines a write saves: its body's non-empty lines (bullets and numbering left out). */
export function lines (body) {
  return String(body || '').split(/\r?\n/).map((l) => l.replace(/^\s*(?:[-*•]|\d+[.)])\s+/, '')).map(norm).filter(Boolean);
}

/** The card's save option, or null: an answer option whose id is `save` / `save:…`. */
export function saveAction (card) {
  if (card?.kind !== 'buttons' && card?.kind !== 'choice') return null;
  return (card.options || []).find((o) => !o.url && SAVE_ID_RE.test(o.id)) || null;
}

/** The text he approved on a card: what he edited before tapping Save, else what the card showed; null if not approved. */
export function approvedText (card, answer) {
  const save = saveAction(card);
  if (!save || !answer || answer.action !== 'option' || answer.option !== save.id) return null;
  return answer.text || card.text || '';
}

export class MemoryGate {
  /**
   * @param judge (text) => Promise<boolean|null>: whether the text is sensitive (null: unknown); injectable for tests
   */
  constructor ({ store, config = null, fetch: fetchImpl = globalThis.fetch, log = () => {}, judge = null, now = nowSec }) {
    this.store = store;
    this.db = store.db;
    this.ai = config?.ai || {};
    this.fetch = fetchImpl;
    this.log = log;
    this.now = now;
    this.judge = judge || ((text) => this.sensitive(text));
    this.cache = new Map();
    this.db.exec(MEMORY_SAVES_SCHEMA);
  }

  chatFor (sessionKey) {
    const key = String(sessionKey || '');
    if (!key) return null;
    const chat = this.store.chatByKey(key) || this.db.prepare('SELECT * FROM chats WHERE lower(session_key) = lower(?)').get(key);
    return chat && !chat.deleted ? chat : null;
  }

  /** The approved cards of a chat, newest first: [{id, lines: Set of normalised lines}]. */
  approvals (chatId) {
    const since = this.now() - APPROVAL_TTL_S;
    const rows = this.db.prepare("SELECT id, spec, answer FROM cards WHERE chat_id = ? AND state = 'answered' ORDER BY created_at DESC, rowid DESC").all(chatId);
    const out = [];
    for (const r of rows) {
      let card, answer;
      try { card = JSON.parse(r.spec); answer = JSON.parse(r.answer || 'null'); } catch { continue; }
      const text = approvedText(card, answer);
      if (text == null || !(Number(answer.at) >= since)) continue;
      out.push({ id: r.id, lines: new Set(lines(text)) });
    }
    return out;
  }

  used (cardId, line) {
    return !!this.db.prepare('SELECT 1 FROM memory_saves WHERE card_id = ? AND line = ?').get(cardId, lineHash(line));
  }

  /**
   * The plugin's claim for one write. → { ok: true, via } or { ok: false, reason } (the reason is for the bot).
   */
  async claim ({ sessionKey = '', toolName = '', params = {} } = {}) {
    if (!WRITE_TOOLS.has(String(toolName))) return { ok: true, via: 'not a memory write' };
    const body = String(params?.episode_body ?? '');
    const source = String(params?.source_description ?? '').trim();
    if (source.length < MIN_SOURCE) {
      this.log(`memory gate: refused a write with no source (${String(toolName)})`);
      return { ok: false, reason: 'Not saved: every fact in memory needs its source. Put where it came from in source_description: his message in this chat and its date, or the record (chat and date, email, diary date).' };
    }
    const want = lines(body);
    if (!want.length) return { ok: false, reason: 'Not saved: there is nothing to save in episode_body.' };
    const chat = this.chatFor(sessionKey);
    if (chat) {
      for (const a of this.approvals(chat.id)) {
        if (want.every((l) => a.lines.has(l)) && !want.some((l) => this.used(a.id, l))) {
          const at = this.now();
          const ins = this.db.prepare('INSERT OR IGNORE INTO memory_saves (card_id, line, at) VALUES (?, ?, ?)');
          for (const l of want) ins.run(a.id, lineHash(l), at);
          this.log(`memory gate: ${want.length} approved line(s) from card ${a.id} in chat ${chat.id}`);
          return { ok: true, via: 'approved', card: a.id };
        }
      }
    }
    let sensitive = null;
    try { sensitive = await this.judge(body); } catch (e) { this.log(`memory gate: judge failed (${e.message})`); }
    if (sensitive === false) return { ok: true, via: 'not sensitive' };
    this.log(`memory gate: refused a ${sensitive ? 'sensitive' : 'unjudged'} write${chat ? ` in chat ${chat.id}` : ''}`);
    const how = chat
      ? 'Show him the exact text first on a suslik_card of kind buttons, the text one fact per line, with options {id: "save", label: "Save"}, {id: "edit", label: "Edit"}, {id: "skip", label: "Skip"}. Save only after he taps Save, exactly the text he approved (his edit, if he made one).'
      : 'Cards work only in his Suslik app chats: ask him there, or leave it unsaved.';
    return { ok: false, reason: `Not saved: ${sensitive ? 'this is sensitive (residence, health, money, plans, relationships or legal matters)' : 'it could not be checked whether this is sensitive'}, so he must approve it first. ${how}` };
  }

  /** The model's judgement: true, false, or null when there is no answer. Cached per text. */
  async sensitive (text) {
    const key = lineHash(text);
    if (this.cache.has(key)) return this.cache.get(key);
    if (!hasClaude(this.ai, OWNER_ID)) return null;
    const model = this.ai.namingModel;
    const r = await claudeMessages(this.fetch, this.ai, {
      model,
      max_tokens: 50,
      system: SENSITIVE_SYSTEM,
      output_config: { format: { type: 'json_schema', schema: SENSITIVE_SCHEMA } },
      messages: [{ role: 'user', content: `<note>\n${String(text).slice(0, 4000)}\n</note>` }],
    }, { timeoutMs: 20_000, log: this.log, label: 'memory gate', userId: OWNER_ID });
    const out = (r.content || []).filter((b) => b.type === 'text').map((b) => b.text).join('');
    let v = null;
    try { const j = JSON.parse(out.slice(out.indexOf('{'), out.lastIndexOf('}') + 1)); v = typeof j.sensitive === 'boolean' ? j.sensitive : null; } catch { v = null; }
    if (v !== null) {
      if (this.cache.size > 500) this.cache.clear();
      this.cache.set(key, v);
    }
    return v;
  }
}
