// SPDX-License-Identifier: AGPL-3.0-only

// A run's live text against its transcript rows.
//
// OpenClaw's final `chat` event (and a stream snapshot after a tool call) carries every reply of the run joined with a
// blank line ("Now the card for sending.\n\nI forwarded the bill…"), while the transcript commits each reply as its own
// row. Shown as one more bubble, the run's text appeared twice (seen in a real chat: the narration before the
// tool call and the answer again, with the card under the copy). These helpers say what of a run's text its rows do
// not show yet.

/** OpenClaw's mark on a row it cut for display (chat.history and session.message stop at 8 000 characters). */
const TRUNCATED = /\s*\n\.\.\.\(truncated\)\.\.\.\s*$/;

const squash = (t) => String(t || '').replace(/\s+/g, ' ').trim();

/** The kept start of a row OpenClaw cut for display, or null when the row is whole. */
export function truncatedHead (text) {
  const t = String(text || '');
  return TRUNCATED.test(t) ? t.replace(TRUNCATED, '') : null;
}

/** [shown] is OpenClaw's cut of [full]: the stored whole text must not be replaced by it. */
export function cutFrom (full, shown) {
  const head = truncatedHead(shown);
  if (head == null) return false;
  const a = squash(full);
  const b = squash(head);
  return a.length > b.length && a.startsWith(b);
}

const escape = (w) => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/**
 * Length of the start of [text] that is [shown] (line breaks and spaces aside; `***` where the transcript hides a
 * secret the live text still has), ending at a word boundary unless [shown] is a cut (`cut`: it may stop mid-word).
 * -1 when [text] does not start with it.
 */
export function matchHead (text, shown, { cut = false } = {}) {
  const t = String(text || '');
  const s = String(shown || '').trim();
  if (!s) return 0;
  const lead = t.length - t.trimStart().length;
  const ends = (n) => (cut || n === t.length || /\s/.test(t[n]) ? n : -1);
  if (t.startsWith(s, lead)) return ends(lead + s.length);
  if (!s.includes('***') && !squash(t).startsWith(squash(s))) return -1;
  const words = s.split(/\s+/).map((w) => escape(w).replace(/\\\*\\\*\\\*/g, '\\S*?'));
  const m = new RegExp(`^\\s*${words.join('\\s+')}`).exec(t);
  return m ? ends(m[0].length) : -1;
}

/** [part] is the start of [full], cut short (at least 24 characters, so a short reply is never taken for one). */
function startOf (part, full) {
  const a = squash(part);
  const b = squash(full);
  return a.length >= 24 && a.length < b.length && b.startsWith(a);
}

/**
 * What of a run's live text (the final reply or a stream snapshot) its committed transcript rows do not show yet.
 * `rows` are the run's bot rows that have their transcript id, oldest first. Each row's text is taken off the start
 * in turn; a row the live text does not start with is skipped (a reply the snapshot does not repeat). A snapshot that
 * is only the start of a row shows nothing new. A row OpenClaw cut for display is given its whole text from the live
 * one (`grow`: up to where the next row starts).
 * Returns `{ rest, grow: [{ row, text }], used }`; `rest` is '' when the rows show all of it; `used`: the rows that
 * showed part of it, in order.
 */
export function unshownText (text, rows) {
  let rest = String(text || '');
  const grow = [];
  const used = [];
  for (let i = 0; i < rows.length && rest.trim(); i++) {
    const r = rows[i];
    const head = truncatedHead(r.text);
    const n = matchHead(rest, head ?? r.text, { cut: head != null });
    if (n < 0) {
      if (startOf(rest, head ?? r.text)) return { rest: '', grow, used: [...used, r] };
      continue;
    }
    used.push(r);
    if (head == null) {
      rest = rest.slice(n);
      continue;
    }
    // The cut row runs on to the next row's start (or to the end).
    let end = rest.length;
    let found = i === rows.length - 1;
    for (const next of rows.slice(i + 1)) {
      const first = String(next.text || '').trim().split('\n')[0].slice(0, 80);
      const at = first.length >= 8 ? rest.indexOf(first, n) : -1;
      if (at >= 0) { end = at; found = true; break; }
    }
    if (!found) return { rest: '', grow, used };
    const whole = rest.slice(0, end).trim();
    if (squash(whole).length > squash(head).length) grow.push({ row: r, text: whole });
    rest = rest.slice(end);
  }
  return { rest: rest.trim(), grow, used };
}
