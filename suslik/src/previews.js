// SPDX-License-Identifier: AGPL-3.0-only

// Short lists for the apps' start (docs/API.md, `?preview=`): the chat list and the inbox carry each chat's last
// message and each notification whole, though a row shows two lines of it (live 2026-11-26: the owner's chat list was
// 434 KB, 209 KB of it last-message text; the inbox 161 KB, 97 KB of it bodies). With `preview=<characters>` those
// texts are cut to that many characters and flagged, and the whole text stays one request away (the chat's messages,
// GET /api/v1/inbox/:id). Without the parameter the answers are as they always were.

import { messageWords } from './answer-text.js';

export const PREVIEW_MIN = 40;
export const PREVIEW_MAX = 2000;

/** The ?preview= value as a length, clamped; null when absent or not a number (whole texts). */
export function previewChars (q) {
  if (q === undefined || q === null || q === '') return null;
  const n = Math.floor(Number(q));
  if (!Number.isFinite(n)) return null;
  return Math.max(PREVIEW_MIN, Math.min(PREVIEW_MAX, n));
}

/** The first `n` UTF-16 units of `s`, never ending in half a surrogate pair; null when `s` is no longer than `n`. */
export function cut (s, n) {
  if (typeof s !== 'string' || s.length <= n) return null;
  let end = n;
  const last = s.charCodeAt(end - 1);
  if (last >= 0xd800 && last <= 0xdbff) end -= 1;
  return s.slice(0, end);
}

/** `row[key]` for a list row, when that is not the text itself: drawings as their titles, then cut; else null. */
function short (row, key, n) {
  const whole = row?.[key];
  if (typeof whole !== 'string') return null;
  const words = messageWords({ role: row.role, text: whole });
  return cut(words, n) ?? (words === whole ? null : words);
}

/** GET /api/v1/chats with ?preview=: each lastMessage.text cut, with textTruncated: true. */
export function previewChats (chats, n) {
  if (!n) return chats;
  return chats.map((c) => {
    const text = short(c.lastMessage, 'text', n);
    return text == null ? c : { ...c, lastMessage: { ...c.lastMessage, text, textTruncated: true } };
  });
}

/** GET /api/v1/inbox with ?preview=: each body cut, with bodyTruncated: true. */
export function previewInbox (items, n) {
  if (!n) return items;
  return items.map((it) => {
    const body = short(it, 'body', n);
    return body == null ? it : { ...it, body, bodyTruncated: true };
  });
}
