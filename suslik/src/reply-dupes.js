// SPDX-License-Identifier: AGPL-3.0-only

// Repair (suslik-admin merge-duplicates): bot replies shown twice.
//
// Until 2026-11-22 a run's final chat event, which joins every reply of the run, was stored as one more bubble beside
// the run's transcript rows (and the run's card went onto that copy). Older copies: a run error shown again with ⚠️,
// a stream that stopped short of its committed row, and a reply the transcript cut at 8 000 characters. Each copy is
// a visible bot message without a transcript id whose text the same run's rows already show. It is merged into the
// row that shows the end of it: its card, mini-app, star, files, Telegram copy and the replies quoting it move there,
// a row OpenClaw cut gets the whole text, and the copy is hidden on every device (`messages.deleted`).
import { dedupeAttachments } from './bridge.js';
import { unshownText } from './run-text.js';

const sameText = (a, b) => String(a).replace(/\s+/g, ' ').trim() === String(b).replace(/\s+/g, ' ').trim();
const WARN = /^\s*⚠️\s*/u;
const has = (v) => !!v && v !== '[]';

function json (s, fallback) {
  try { return JSON.parse(s); } catch { return fallback; }
}

/** What to do with one copy: `{ keep, kind, text? }` (merge into `keep`), or `{ why }` (not a copy, or not safely). */
function judge (copy, committed) {
  const visible = committed.filter((m) => !m.hidden);
  if (WARN.test(copy.text)) {
    const keep = visible.find((m) => sameText(m.text, copy.text.replace(WARN, '')));
    if (keep) return { keep, kind: 'error' };
  }
  const { rest, grow, used } = unshownText(copy.text, committed);
  if (rest || !used.length) return { why: 'its own text (e.g. a card of its own)' };
  const keep = [...used].reverse().find((m) => !m.hidden);
  if (!keep) return { why: 'the rows it repeats were deleted' };
  if (has(copy.card) && has(keep.card)) return { why: `both it and ${keep.id} carry a card` };
  if (has(copy.widget) && has(keep.widget)) return { why: `both it and ${keep.id} carry a mini-app` };
  const g = grow.find((x) => x.row.id === keep.id);
  const kind = g ? 'cut' : used.length > 1 ? 'joined' : sameText(copy.text, keep.text) ? 'same' : 'part';
  return { keep, kind, ...(g ? { text: g.text } : {}) };
}

/** Every copy, with what would happen to it. */
export function findDuplicateReplies (db) {
  const groups = db.prepare(`SELECT chat_id, run_id FROM messages WHERE role = 'assistant' AND hidden = 0 AND run_id IS NOT NULL
    GROUP BY chat_id, run_id HAVING SUM(oc_id IS NULL) > 0 AND SUM(oc_id IS NOT NULL) > 0 ORDER BY chat_id, MIN(id)`).all();
  const found = [];
  for (const g of groups) {
    const rows = db.prepare("SELECT * FROM messages WHERE chat_id = ? AND run_id = ? AND role = 'assistant' ORDER BY id").all(g.chat_id, g.run_id);
    const committed = rows.filter((m) => m.oc_id);
    for (const copy of rows.filter((m) => !m.oc_id && !m.hidden && !m.streaming)) {
      found.push({ chatId: g.chat_id, runId: g.run_id, copy, ...judge(copy, committed) });
    }
  }
  return found;
}

const tableExists = (db, name) => !!db.prepare("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?").get(name);

/** Moves what hangs on [copy] onto [keep] and hides the copy. Returns the messages to announce again. */
function merge (db, store, chatId, copy, keep, text) {
  const fields = {};
  const carried = [];
  if (text && text !== keep.text) { fields.text = text; carried.push('whole text'); }
  if (has(copy.card) && !has(keep.card)) {
    fields.card = copy.card;
    db.prepare('UPDATE cards SET message_id = ? WHERE chat_id = ? AND message_id = ?').run(keep.id, chatId, copy.id);
    carried.push('card');
  }
  if (has(copy.widget) && !has(keep.widget)) {
    fields.widget = copy.widget;
    if (tableExists(db, 'widgets')) db.prepare('UPDATE widgets SET message_id = ? WHERE chat_id = ? AND message_id = ?').run(keep.id, chatId, copy.id);
    carried.push('mini-app');
  }
  if (copy.favourite_at > 0 && !(keep.favourite_at > 0)) {
    fields.favourite_at = copy.favourite_at;
    fields.favourite_changed_at = Math.max(copy.favourite_changed_at, keep.favourite_changed_at);
    carried.push('star');
  }
  const files = json(copy.attachments, []);
  if (files.length) {
    const before = json(keep.attachments, []);
    const after = dedupeAttachments([...before, ...files]);
    if (after.length !== before.length) { fields.attachments = JSON.stringify(after); carried.push('files'); }
  }
  if (!keep.reply_to && copy.reply_to) {
    fields.reply_to = copy.reply_to;
    fields.reply_quote = copy.reply_quote;
  }
  if (tableExists(db, 'tg_posts') && !db.prepare('SELECT 1 FROM tg_posts WHERE chat_id = ? AND message_id = ?').get(chatId, keep.id)) {
    if (db.prepare('UPDATE tg_posts SET message_id = ? WHERE chat_id = ? AND message_id = ?').run(keep.id, chatId, copy.id).changes) carried.push('telegram copy');
    db.prepare('UPDATE OR IGNORE tg_file_posts SET message_id = ? WHERE chat_id = ? AND message_id = ?').run(keep.id, chatId, copy.id);
  }
  const changed = [];
  if (Object.keys(fields).length) changed.push(store.updateMessage(chatId, keep.id, fields));
  for (const r of db.prepare('SELECT id FROM messages WHERE chat_id = ? AND reply_to = ?').all(chatId, copy.id)) {
    changed.push(store.updateMessage(chatId, r.id, { reply_to: keep.id }));
    carried.push(`reply ${r.id}`);
  }
  store.q.hideMessage.run(chatId, copy.id);
  return { changed, carried };
}

/**
 * Lists the copies (dry run) or merges them (`apply`), in one transaction; then every device of each chat's owner is
 * told: the kept messages as `message` events, the copies as `messages.deleted`.
 */
export function mergeDuplicateReplies (bridge, { apply = false } = {}) {
  const { store } = bridge;
  const { db } = store;
  const found = findDuplicateReplies(db);
  const report = (f, carried = undefined) => ({
    chatId: f.chatId, runId: f.runId, copy: f.copy.id, keep: f.keep?.id ?? null, kind: f.kind ?? null, why: f.why ?? null,
    ...(carried ? { carried } : {}),
    copyText: f.copy.text.replace(/\s+/g, ' ').slice(0, 60), keepText: f.keep ? f.keep.text.replace(/\s+/g, ' ').slice(0, 60) : null,
  });
  const merges = found.filter((f) => f.keep);
  const skipped = found.filter((f) => !f.keep).map((f) => report(f));
  if (!apply) return { apply: false, merged: merges.map((f) => report(f)), skipped };
  const announce = [];
  const merged = store.tx(() => merges.map((f) => {
    const { changed, carried } = merge(db, store, f.chatId, f.copy, f.keep, f.text);
    announce.push({ chatId: f.chatId, changed, copy: f.copy.id });
    return report(f, carried);
  }));
  const byChat = new Map();
  for (const a of announce) {
    for (const m of a.changed) bridge.emitMessage(m);
    byChat.set(a.chatId, [...(byChat.get(a.chatId) || []), a.copy]);
  }
  for (const [chatId, ids] of byChat) {
    const chat = store.chatById(chatId);
    if (!chat) continue;
    bridge.emit('messages.deleted', { chatId, messageIds: ids }, chat.user_id);
    bridge.emitChat(chat);
  }
  return { apply: true, merged, skipped };
}
