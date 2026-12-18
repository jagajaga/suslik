// SPDX-License-Identifier: AGPL-3.0-only

// The smart auto-archive's rules (organiser.js uses them at the Normal and Aggressive levels; Gentle keeps the
// organiser's own model judgement). Normal has the clocks below (decide); Aggressive one plain rule (unused). Pure: everything here is computed from a chat's signals, so the tests and the
// dry run can call it directly.
//
//   kind       what the chat is for him, from structure only (docs/NO_VOCABULARIES.md): a feed (he never writes there,
//              or an automation or digest posts into it and he rarely answers), a muted chat, a one-off question, or
//              a conversation he keeps up.
//   clock      how long each kind may sit unused before it goes, per level; a conversation's clock follows its own
//              rhythm (a monthly chat quiet three weeks is normal, a daily one quiet five days is fading).
//   learning   each kind's clock stretches with his undos for that kind; a reason he rejected for a chat is never used
//              for that chat again.
//   reason     one plain line, the duration in words.

import anyAscii from 'any-ascii';

const DAY = 86400;

export const LEVELS = ['gentle', 'normal', 'aggressive'];
export const LEVEL_TEXT = {
  gentle: { title: 'Gentle', detail: 'Only chats that are clearly done; Suslik asks the model about the rest' },
  normal: { title: 'Normal', detail: 'Also feeds after a week unopened and chats that went quiet for their rhythm' },
  aggressive: { title: 'Aggressive', detail: 'Keeps only what you used in the last 7 days, pinned, kept, or waiting for you' },
};
export const levelRank = (l) => Math.max(0, LEVELS.indexOf(l));
export const isLevel = (l) => LEVELS.includes(l);

/**
 * Days each kind may sit unused, per level. A conversation goes once it has been quiet for `mult` times its rhythm,
 * never sooner than `floor` days; without a rhythm yet, after `noRhythm` days.
 */
export const CLOCKS = {
  normal: { feed: 7, muted: 7, oneOff: 14, mult: 4, floor: 21, noRhythm: 30 },
};
/** Aggressive: a chat not used for this many days leaves the list. */
export const UNUSED_DAYS = 7;
/**
 * Aggressive: something that waits for him (an Inbox item, an open card, a question) holds its chat this many days.
 * Twice the list's own week: he sees it through one whole week more than an unused chat, and what nobody answered in
 * two weeks is not being waited for any more. It stays open in the Inbox and in the archived chat.
 */
export const WAITS_DAYS = 14;
/** A feed he opened on this many days of the last ACTIVE_DAYS is one he uses: kept. */
export const ACTIVE_OPENS = 3;
export const ACTIVE_DAYS = 14;
/** A bot post he answered within this long counts as answered (his reply rate). */
export const REPLY_WINDOW = 3 * DAY;
/** A message more than this after the one before starts a new turn (a post), not a second bubble of a reply. */
const TURN_GAP = 10 * 60;

/**
 * His engagement in a chat from its visible messages ({ id, role, date }, oldest first): his writes, the days he
 * wrote on, the bot's own posts (turns it started, not answers to him) and how many of those he answered.
 */
export function engagement (msgs) {
  let writes = 0; let posts = 0; let replied = 0; let lastWrote = 0;
  const days = new Set();
  const open = []; // posts still waiting for an answer, by date
  let prev = null;
  for (const m of msgs) {
    if (m.role === 'user') {
      writes++; lastWrote = m.date; days.add(Math.floor(m.date / DAY));
      while (open.length) { if (m.date - open.shift() <= REPLY_WINDOW) replied++; }
    } else if (m.role === 'assistant') {
      // A reply to him comes within minutes; a message long after anything else is the bot's own post.
      const startsTurn = !prev || m.date - prev.date > TURN_GAP;
      if (startsTurn) { posts++; open.push(m.date); }
    }
    prev = m;
  }
  return { writes, writeDays: days.size, lastWrote, posts, replied, replyRate: posts ? replied / posts : null };
}

/**
 * The chat's kind: feed | muted | oneOff | conversation. A feed is a chat he never writes in, an automation's chat, or
 * one where the bot posts much more than he answers (five posts or more, at most one in five answered).
 */
export function kindOf ({ eng, muted = false, bound = false, series = false, meeting = false }) {
  if (muted) return 'muted';
  if (meeting) return eng.writes <= 2 && eng.writeDays <= 1 && eng.writes > 0 ? 'oneOff' : 'conversation'; // never a feed
  if (bound || series || eng.writes === 0) return 'feed';
  if (eng.posts >= 5 && eng.replyRate !== null && eng.replyRate <= 0.2 && eng.writes <= eng.posts / 5) return 'feed';
  if (eng.writes <= 2 && eng.writeDays <= 1) return 'oneOff';
  return 'conversation';
}

/** How much his undos for a kind stretch its clock: 1 with none, up to 5 when he undoes everything. */
export function stretch (ok = 0, undone = 0) { return 1 + 4 * undone / (ok + undone + 4); }

/** "5 days", "3 weeks", "2 months": a span of seconds in words. */
export function span (sec) {
  const d = Math.max(1, Math.round(sec / DAY));
  if (d < 14) return `${d} day${d === 1 ? '' : 's'}`;
  if (d < 60) { const w = Math.round(d / 7); return `${w} weeks`; }
  const mo = Math.round(d / 30);
  return mo < 12 ? `${mo} months` : 'over a year';
}

/** A rhythm of `days` between uses, in words. */
export function rhythmWords (days) {
  if (days <= 2) return 'daily';
  if (days <= 5) return 'every few days';
  if (days <= 10) return 'weekly';
  if (days <= 21) return 'every few weeks';
  if (days <= 45) return 'monthly';
  return 'now and then';
}

/** A Telegram chat's feed clock is this many times longer: his reads there are invisible, only his replies count. */
export const TELEGRAM_FEED = 3;

/**
 * The rule decision for one chat at a level: { code, reason } when it should go, else null. `s` holds the signals:
 * kind, now, lastOpened, lastWrote, lastUse (opened or wrote), lastMessage (anyone's), rhythm (days), opensRecent (days
 * opened in the last ACTIVE_DAYS), telegram (he reads it in Telegram too, where opening it is invisible), kept (reason
 * codes he rejected for this chat), stretch ({ kind: factor }), active(t) (days he used Suslik anywhere since t: the
 * clocks count those, so days away from the app do not empty his list).
 */
export function decide (s, level) {
  const c = CLOCKS[level];
  if (!c) return null;
  const k = s.stretch?.[s.kind] || 1;
  const kept = new Set(s.kept || []);
  const active = s.active || ((t) => (s.now - t) / DAY);
  const go = (code, reason) => (kept.has(code) ? null : { code, reason });
  if (s.kind === 'feed' || s.kind === 'muted') {
    if (s.telegram) {
      // Opening it in Telegram leaves no trace here: only his replies count, on a longer clock.
      const since = s.lastWrote || s.created || 0;
      if (active(since) < c[s.kind] * TELEGRAM_FEED * k) return null;
      return go(s.kind, s.lastWrote ? `${s.kind === 'muted' ? 'Muted; n' : 'N'}o reply from you in ${span(s.now - since)}` : `${s.kind === 'muted' ? 'Muted; ' : ''}Posts only; you never replied`);
    }
    if ((s.opensRecent || 0) >= ACTIVE_OPENS) return null; // a feed he reads
    const since = Math.max(s.lastOpened || 0, s.lastWrote || 0);
    if (active(since || s.created || 0) < c[s.kind] * k) return null;
    if (!since) return go(s.kind, s.kind === 'muted' ? 'Muted; you never opened it' : 'Posts only; you never opened it');
    return go(s.kind, `${s.kind === 'muted' ? 'Muted' : 'Posts only'}; you haven't opened it in ${span(s.now - since)}`);
  }
  const last = Math.max(s.lastMessage || 0, s.telegram ? s.lastWrote || 0 : s.lastUse || 0);
  const quiet = active(last);
  if (s.kind === 'oneOff') {
    if (quiet < c.oneOff * k) return null;
    return go('oneOff', `One-off question, ${span(s.now - last)} ago`);
  }
  if (s.rhythm > 0) {
    if (quiet < Math.max(c.mult * s.rhythm, c.floor) * k) return null;
    return go('faded', `Quiet ${span(s.now - last)}; you usually talk ${rhythmWords(s.rhythm)}`);
  }
  if (quiet < c.noRhythm * k) return null;
  return go('quiet', `Quiet for ${span(s.now - last)}`);
}

/**
 * Aggressive: { code, reason } for a chat not used in the last UNUSED_DAYS, else null. Used is: he opened it or wrote in
 * it, it was made, or (not in a feed or a muted chat, whose posts are not his use) a message came. Counted back from
 * `lastActive`, the last time he used Suslik at all, so time away from the app does not empty his list. `telegram`: he
 * may read it there, where opening it leaves no trace.
 */
export function unused (s) {
  const posts = s.kind === 'feed' || s.kind === 'muted';
  const last = Math.max(s.lastUse || 0, s.created || 0, posts ? 0 : s.lastMessage || 0);
  if ((s.lastActive || s.now) - last < UNUSED_DAYS * DAY) return null;
  if (s.telegram) return { code: 'unused', reason: s.lastWrote ? `You last wrote here ${span(s.now - s.lastWrote)} ago` : 'You never wrote here' };
  return { code: 'unused', reason: s.lastUse ? `Not used in ${span(s.now - s.lastUse)}` : 'You never opened it' };
}

/** The days he used Suslik (wrote or opened any chat), as sorted day numbers; active(t) counts those after t. */
export function activeDays (dayNumbers) {
  const days = [...new Set(dayNumbers)].sort((a, b) => a - b);
  return (t) => {
    const d = Math.floor(t / DAY);
    let lo = 0; let hi = days.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (days[mid] <= d) lo = mid + 1; else hi = mid; }
    return days.length - lo;
  };
}

/** Lower case, accents and scripts folded to ASCII where a library can (any-ascii), for matching registry names. */
export function foldName (s) {
  return anyAscii(String(s || '').normalize('NFKC')).toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
}

/**
 * The registered people a chat's text names: a person's full registered name (two words or more) as whole words, so a
 * first name that is also a common word never matches. `people` are { id, key } with key their folded name; the text
 * is folded the same way (foldName).
 */
export function peopleIn (text, people) {
  const hay = ` ${text} `;
  return people.filter((p) => p.key.split(' ').filter(Boolean).length >= 2 && hay.includes(` ${p.key} `));
}
