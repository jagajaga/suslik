// SPDX-License-Identifier: AGPL-3.0-only

// The drawn blocks of an answer (docs/API.md "Drawings in an answer") as words. The bot writes one as a fenced block with
// one of the languages BLOCKS, and the apps draw it; everywhere the gateway shows an answer as plain text, or hands it on
// to something that cannot draw (the Telegram copy, a list row, speech, a model that names the chat), the block is
// `[<its title>]`, or nothing without one. test/answer-text.test.js lists every such place. `Message.text` itself always
// keeps the block.

/** The languages of a drawn block's fence. */
export const BLOCKS = ['view', 'svg'];

const FENCE = /^[ \t]*(`{3,}(?=[^`]*$)|~{3,})[ \t]*([^\s`]*)/;
const TITLE_MAX = 200;
const ENTITY = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" };

/** Markdown with its drawn blocks as words. A block still open (being written) counts to the end. */
export function answerAsText (markdown) {
  const src = String(markdown ?? '');
  if (!src.includes('```') && !src.includes('~~~')) return src;
  const lines = src.split('\n');
  const out = [];
  for (let i = 0; i < lines.length; i++) {
    const fence = FENCE.exec(lines[i]);
    if (!fence) { out.push(lines[i]); continue; }
    let end = i + 1;
    while (end < lines.length && !closes(lines[end], fence[1])) end++;
    if (!BLOCKS.includes(fence[2].toLowerCase())) {
      out.push(...lines.slice(i, end + 1)); // another language: a block quoted inside it is code
    } else {
      const title = blockTitle(lines.slice(i + 1, end).join('\n'));
      if (title) out.push(`[${title}]`);
      else if (!out.at(-1)?.trim()) while (end + 1 < lines.length && !lines[end + 1].trim()) end++; // no gap where it was
    }
    i = end;
  }
  return out.join('\n');
}

/** A stored message's text where nothing can be drawn. The owner's own messages stay as he wrote them. */
export const messageWords = (m) => (m?.role === 'user' ? String(m.text ?? '') : answerAsText(m?.text));

/** The block's <title>, one line; '' without one. It reads the bot's text once, whatever its size and shape. */
export function blockTitle (block) {
  const s = withoutComments(String(block ?? ''));
  const open = s.search(/<title[\s>]/i);
  const from = open < 0 ? -1 : s.indexOf('>', open);
  if (from < 0) return '';
  const length = s.slice(from).search(/<\/title/i);
  if (length < 0) return '';
  const title = s.slice(from + 1, from + length)
    .replace(/<\/?[a-z][^<>]*>/gi, ' ')
    .replace(/&(\w+);/g, (as, name) => (Object.hasOwn(ENTITY, name) ? ENTITY[name] : as))
    .replace(/\s+/g, ' ').trim();
  return title.length > TITLE_MAX ? `${title.slice(0, TITLE_MAX - 1).replace(/[\ud800-\udbff]$/, '').trimEnd()}…` : title;
}

function closes (line, mark) {
  const t = line.trim();
  return t.length >= mark.length && t === mark[0].repeat(t.length);
}

function withoutComments (src) {
  let s = '';
  let at = 0;
  for (let open; (open = src.indexOf('<!--', at)) >= 0;) {
    s += src.slice(at, open);
    const end = src.indexOf('-->', open + 4);
    at = end < 0 ? src.length : end + 3;
  }
  return s + src.slice(at);
}
