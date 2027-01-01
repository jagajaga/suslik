// SPDX-License-Identifier: AGPL-3.0-only

// What the owner's memory knows about the names in what the bot reads (docs/MEMORY.md "Known by name"). The
// suslik-cards plugin sends the text of a tool's answer, or of his message, before the bot sees it; graph-tools names
// the cards in it (POST /memory/known: names only, no search, no model), and the plugin puts them under it.
//
// And his life these days (GET /memory/now), which the plugin puts at the start of every chat of his.
//
// Only in the owner's own chats: a card holds his private life, so a group, another person's chat, a scheduled job or
// a session nobody knows gets nothing.
import { OWNER_ID } from './auth.js';

/** Characters of one text looked at: graph-tools reads no more (graph-tools/cards.py KNOWN_TEXT). */
export const MAX_TEXT = 100_000;
/** How long the bot waits for it, in ms. Without an answer it reads the text as it is. */
export const KNOWN_MS = 1200;
/** How old his life these days may get before it is asked for again, in ms; the chat never waits for that. */
export const NOW_MS = 5 * 60_000;
/** OpenClaw's session keys name what a chat is: `agent:<id>:<channel>:group:<id>`, `…:channel:<id>`. */
const SHARED_KEY = /:(?:group|channel):/i;

export class Known {
  constructor ({ store, graphs, log = () => {} }) {
    this.store = store;
    this.db = store.db;
    this.graphs = graphs;
    this.log = log;
    this.held = null;                                    // the last good { text, ids }
    this.at = 0;
    this.asking = null;
  }

  /** Whether the session is a chat of the owner alone. */
  owners (sessionKey) {
    const key = String(sessionKey || '');
    if (!key || SHARED_KEY.test(key)) return false;
    const chat = this.store.chatByKey(key) || this.db.prepare('SELECT * FROM chats WHERE lower(session_key) = lower(?)').get(key);
    return !!chat && !chat.deleted && Number(chat.user_id) === OWNER_ID;
  }

  /** His life these days: → { ok: true, text, ids }, at once from what is held (the first time it waits), or { ok: false }. */
  async now ({ sessionKey = '' } = {}) {
    if (!this.graphs?.enabled || !this.owners(sessionKey)) return { ok: false };
    if (Date.now() - this.at > NOW_MS && !this.asking) {
      this.asking = this.graphs.lifeNow({ timeoutMs: 10_000 })
        .then((r) => { this.held = r; this.at = Date.now(); }, (e) => { this.log(`life now: ${e.message}`); })
        .finally(() => { this.asking = null; });
    }
    if (!this.held) await Promise.race([this.asking, new Promise((r) => { setTimeout(r, KNOWN_MS).unref?.(); })]);
    return this.held ? { ok: true, ...this.held } : { ok: false };
  }

  /** → { ok: true, cards: [{ id, line }] }, or { ok: false } where his memory is not to be told. Never throws. */
  async look ({ sessionKey = '', text = '', skip = [] } = {}) {
    if (!this.graphs?.enabled || !this.owners(sessionKey)) return { ok: false };
    if (typeof text !== 'string' || !text.trim()) return { ok: true, cards: [] };
    try {
      const cards = await this.graphs.known(text.slice(0, MAX_TEXT), Array.isArray(skip) ? skip.map(String).slice(0, 500) : [], { timeoutMs: KNOWN_MS });
      return { ok: true, cards };
    } catch (e) {
      this.log(`known: ${e.message}`);
      return { ok: false };
    }
  }
}
