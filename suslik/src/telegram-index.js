// SPDX-License-Identifier: AGPL-3.0-only

// The owner's Telegram backup (tdl exports: <root>/messages/<chatId>__<name>/<date>.json, users.json id → name) as an
// index of who wrote what: per Telegram user, how many messages, in which chats, and their latest lines; per private
// chat, its latest lines both ways. Built in the background, at most once an hour (the backup grows once a day).

import fs from 'node:fs';
import path from 'node:path';

const KEEP_PER_USER = 40;
const KEEP_PER_DM = 60;
const MAX_AGE_MS = 60 * 60_000;

export const normName = (s) => String(s ?? '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();

export class TelegramIndex {
  constructor ({ root, usersFile, log = () => {}, now = () => Date.now() }) {
    this.root = root;
    this.usersFile = usersFile;
    this.log = log;
    this.now = now;
    this.built = 0;
    this.building = null;
    this.users = new Map();      // id → name
    this.byName = new Map();     // normalised name → [ids]
    this.byUser = new Map();     // id → { count, chats: Map(title → n), recent: [{ chat, date, text }] }
    this.dms = new Map();        // chat id → [{ date, from, text }]
    this.chatTitles = new Map(); // chat id → title
  }

  available () { return !!(this.root && fs.existsSync(path.join(this.root, 'messages'))); }

  /** The index, (re)built when older than an hour; the previous one serves while a rebuild runs. */
  async ready () {
    if (!this.available()) return this;
    if (this.now() - this.built > MAX_AGE_MS && !this.building) {
      this.building = this.build().catch((e) => this.log(`telegram index: ${e.message}`)).finally(() => { this.building = null; });
    }
    if (!this.built && this.building) await this.building;
    return this;
  }

  async build () {
    const t0 = this.now();
    const users = new Map();
    try {
      for (const [id, name] of Object.entries(JSON.parse(fs.readFileSync(this.usersFile, 'utf8')))) users.set(Number(id), String(name));
    } catch { /* no users file: ids only */ }
    const byUser = new Map();
    const dms = new Map();
    const titles = new Map();
    const dir = path.join(this.root, 'messages');
    for (const slug of await fs.promises.readdir(dir)) {
      const m = slug.match(/^(-?\d+)__(.*)$/);
      if (!m) continue;
      const chatId = Number(m[1]);
      const title = m[2].replace(/_/g, ' ');
      titles.set(chatId, title);
      let files;
      try { files = (await fs.promises.readdir(path.join(dir, slug))).filter((f) => f.endsWith('.json')).sort(); } catch { continue; }
      for (const f of files) {
        const each = (msg) => {
          const text = String(msg.text ?? '').trim();
          const from = msg.raw?.FromID?.UserID ?? (msg.raw?.Out ? -1 : chatId);
          const date = Number(msg.date) || 0;
          if (users.has(chatId) || chatId > 0 && !users.size) {
            // A private chat: keep its latest lines both ways.
            if (text) push(dms, chatId, { date, from, text: text.slice(0, 400) }, KEEP_PER_DM);
          }
          if (from > 0) {
            let u = byUser.get(from);
            if (!u) byUser.set(from, (u = { count: 0, chats: new Map(), recent: [] }));
            u.count++;
            u.chats.set(title, (u.chats.get(title) || 0) + 1);
            if (text) { u.recent.push({ chat: title, chatId, date, text: text.slice(0, 300) }); if (u.recent.length > KEEP_PER_USER * 2) u.recent = u.recent.sort((a, b) => b.date - a.date).slice(0, KEEP_PER_USER); }
          }
        };
        try { await readMessages(path.join(dir, slug, f), 1 << 20, each); } catch { /* unreadable */ }
      }
      await new Promise((r) => setImmediate(r));
    }
    for (const u of byUser.values()) u.recent = u.recent.sort((a, b) => b.date - a.date).slice(0, KEEP_PER_USER);
    for (const [k, a] of dms) dms.set(k, a.sort((x, y) => y.date - x.date).slice(0, KEEP_PER_DM));
    const byName = new Map();
    for (const [id, name] of users) { const k = normName(name); if (k) byName.set(k, [...(byName.get(k) || []), id]); }
    Object.assign(this, { users, byUser, dms, byName, chatTitles: titles, built: this.now() });
    this.log(`telegram index: ${users.size} people, ${byUser.size} authors, ${dms.size} private chats in ${this.now() - t0} ms`);
  }

  /** Telegram user ids whose display name is one of [names] (exact, case and punctuation folded). */
  idsForNames (names) {
    const out = new Set();
    for (const n of names) for (const id of this.byName.get(normName(n)) || []) out.add(id);
    return [...out];
  }
}

/**
 * The messages of one tdl export, streamed: an export can be hundreds of MB (a chat's first backfill), more than the
 * gateway's heap. Each top-level object of its "messages" array is parsed on its own, only the fields used are kept.
 */
export async function readMessages (file, chunkSize = 1 << 20, onMessage = null) {
  const out = [];
  let state = 0;       // 0 before "messages":[, 1 inside the array, 2 done
  let head = '';
  let depth = 0;
  let inStr = false;
  let esc = false;
  let cur = [];
  for await (const chunk of fs.createReadStream(file, { encoding: 'utf8', highWaterMark: chunkSize })) {
    let i = 0;
    if (state === 0) {
      head += chunk;
      const at = head.search(/"messages"\s*:\s*\[/);
      if (at < 0) { head = head.slice(-64); continue; }
      const start = head.indexOf('[', at) + 1;
      const rest = head.slice(start);
      head = '';
      state = 1;
      scan(rest);
      continue;
    }
    if (state === 1) scan(chunk);
    function scan (text) {
      let from = 0;
      for (i = 0; i < text.length && state === 1; i++) {
        const c = text[i];
        if (depth === 0) {
          if (c === '{') { depth = 1; from = i; inStr = false; esc = false; } else if (c === ']') state = 2;
          continue;
        }
        if (inStr) {
          if (esc) esc = false; else if (c === '\\') esc = true; else if (c === '"') inStr = false;
          continue;
        }
        if (c === '"') inStr = true;
        else if (c === '{') depth++;
        else if (c === '}' && --depth === 0) {
          cur.push(text.slice(from, i + 1));
          try {
            const m = JSON.parse(cur.join(''));
            const slim = { date: m.date, text: m.text, raw: { FromID: m.raw?.FromID ?? null, Out: m.raw?.Out ?? false } };
            if (onMessage) onMessage(slim); else out.push(slim);
          } catch { /* a broken record */ }
          cur = [];
        }
      }
      if (depth > 0) cur.push(text.slice(from));
    }
  }
  return out;
}

function push (map, key, item, keep) {
  let a = map.get(key);
  if (!a) map.set(key, (a = []));
  a.push(item);
  if (a.length > keep * 2) map.set(key, a.sort((x, y) => y.date - x.date).slice(0, keep));
}
