// SPDX-License-Identifier: AGPL-3.0-only

// A chat about several chats ("Chat about these" on chats selected in the chat list): what the bot is given about
// each source chat and the visible first message that names them, each a suslik://chat link.
//
// Budget rules (characters of the prompt block):
// - The whole block fits in `budget` (default 120 000).
// - Every chat gets its header (title, how many messages, first and last date).
// - What is left is shared among the chats (water-filling, as for meeting transcripts): a short chat keeps all its
//   turns, and the others split the rest, so one long chat cannot crowd out the others.
// - A chat cut to fit keeps its newest turns (the end of a conversation is what it came to) behind a line saying how
//   many earlier messages were left out.
// - One bot answer is at most BOT_MAX characters, an owner message OWNER_MAX; files are named, not included.
// - When anything was cut, the visible message says so.

import { shares } from './meeting-context.js';

export const DEFAULT_BUDGET = 120_000;
export const BOT_MAX = 2_000;
export const OWNER_MAX = 1_500;
export const MIN_CHATS = 2;
export const MAX_CHATS = 10;

const clip = (s, n) => (s.length > n ? `${s.slice(0, n).trimEnd()} […]` : s);

function day (sec, lang) {
  const d = new Date(sec * 1000);
  return d.toLocaleDateString(lang === 'ru' ? 'ru-RU' : 'en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
}

/** One message as a transcript line ("Owner: …" / "Bot: …"), files named; null for nothing to show. */
export function turnLine (m) {
  let atts = [];
  try { atts = JSON.parse(m.attachments || '[]'); } catch { /* none */ }
  const text = String(m.text || '').trim();
  const files = atts.map((a) => a?.name).filter(Boolean);
  if (!text && !files.length) return null;
  const who = m.role === 'user' ? 'Owner' : 'Bot';
  const body = clip(text.replace(/\n{3,}/g, '\n\n'), m.role === 'user' ? OWNER_MAX : BOT_MAX);
  return `${who}: ${body}${files.length ? `${body ? ' ' : ''}[files: ${files.join(', ')}]` : ''}`;
}

/** "A + B" / "A + B + 3 more" (RU: "ещё 3"), at most 128 characters. */
export function mergedTitle (titles, lang = 'en') {
  const t = titles.map((s) => String(s || '').trim() || '…');
  const head = t.slice(0, 2).join(' + ');
  const more = t.length - 2;
  const out = more > 0 ? `${head} + ${lang === 'ru' ? `ещё ${more}` : `${more} more`}` : head;
  return out.length > 128 ? `${out.slice(0, 127)}…` : out;
}

/**
 * sources: [{ id, title, origin, messages: [rows oldest first] }] → { title, prompt, message, trimmed }.
 * `prompt` is the hidden context (sent before his first message), `message` the bot's visible first line.
 */
export function buildChatsContext (sources, { lang = 'en', budget = DEFAULT_BUDGET } = {}) {
  const ru = lang === 'ru';
  const chats = sources.map((s) => {
    const lines = s.messages.map(turnLine).filter(Boolean);
    const first = s.messages[0]?.date;
    const last = s.messages[s.messages.length - 1]?.date;
    const when = first ? (day(first, lang) === day(last, lang) ? day(first, lang) : `${day(first, lang)} – ${day(last, lang)}`) : '';
    const head = `## Chat "${s.title}"${s.origin === 'telegram' ? ' (a Telegram chat)' : ''} — ${s.messages.length} messages${when ? `, ${when}` : ''}`;
    return { ...s, lines, head };
  });
  const intro = `[Context: the owner started this chat from ${chats.length} of his chats, to talk about them together. Below is each chat's conversation (Owner / Bot turns, oldest first; long answers clipped, files only named). Use it to answer about them as a whole; ask if something he refers to is not here.]`;
  const fixed = intro.length + chats.reduce((n, c) => n + c.head.length + 2, 0) + 64 * chats.length;
  const sizes = chats.map((c) => c.lines.reduce((n, l) => n + l.length + 1, 0));
  const room = shares(sizes, Math.max(0, budget - fixed));
  let trimmed = false;
  const blocks = chats.map((c, i) => {
    if (sizes[i] <= room[i]) return `${c.head}\n${c.lines.join('\n')}`;
    trimmed = true;
    const kept = [];
    let used = 0;
    for (let j = c.lines.length - 1; j >= 0; j--) {
      const n = c.lines[j].length + 1;
      if (used + n > room[i]) break;
      kept.unshift(c.lines[j]);
      used += n;
    }
    const left = c.lines.length - kept.length;
    return `${c.head}\n[${left} earlier messages left out to fit; the newest are below.]${kept.length ? `\n${kept.join('\n')}` : ''}`;
  });
  const prompt = `${intro}\n\n${blocks.join('\n\n')}`;
  const list = chats.map((c, i) => `${i + 1}. [${c.title.replace(/[[\]]/g, '')}](suslik://chat/${c.id})`).join('\n');
  const note = trimmed
    ? (ru ? '\n\nДлинные чаты пришлось сократить: я вижу их последние сообщения.' : '\n\nLong chats had to be shortened: I see their latest messages.')
    : '';
  const message = ru
    ? `Этот чат объединяет ${chats.length} ${chats.length < 5 ? 'чата' : 'чатов'}:\n${list}\n\nСпрашивайте о них вместе.${note}`
    : `This chat brings together ${chats.length} chats:\n${list}\n\nAsk me about them together.${note}`;
  return { title: mergedTitle(chats.map((c) => c.title), lang), prompt, message, trimmed };
}
