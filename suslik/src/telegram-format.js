// SPDX-License-Identifier: AGPL-3.0-only

// Markdown (as the bot writes it) -> Telegram Bot API HTML, split to Telegram's message limits.
// Pure functions; used by the Telegram mirror (telegram-mirror.js).

/** Telegram's limits: text message and media caption, in characters after entity parsing. */
export const TG_TEXT_LIMIT = 4096;
export const TG_CAPTION_LIMIT = 1024;

export function escapeHtml (s) {
  return String(s).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' })[c]);
}

const escapeAttr = (s) => escapeHtml(s).replace(/"/g, '&quot;');

/** Inline markdown of one line (already outside code blocks) -> HTML. */
export function inlineHtml (text) {
  const slots = [];
  const hold = (html) => `\u0000${slots.push(html) - 1}\u0000`;
  // A backslash-escaped markup character is that character, as in the app's Markdown (the app's comment lists escape
  // the quoted fragments this way). An escaped backtick must not open a code span, so it goes first.
  let s = String(text).replace(/\\`/g, () => hold('`'));
  // Code spans next: nothing inside them is markup.
  s = s.replace(/(`+)([^`\n]+?)\1/g, (_, __, code) => hold(`<code>${escapeHtml(code)}</code>`));
  s = s.replace(/\\([*_~[\]\\])/g, (_, c) => hold(c));
  // Links [text](url): only http(s)/tg/mailto/suslik targets become links.
  s = s.replace(/\[([^\]\n]+)\]\(((?:https?|tg|mailto|suslik):[^)\s]+)\)/g, (_, label, url) => hold(`<a href="${escapeAttr(url)}">${inlineHtml(label)}</a>`));
  s = escapeHtml(s);
  s = s.replace(/\*\*(?=\S)([^\n]*?\S)\*\*/g, '<b>$1</b>');
  s = s.replace(/__(?=\S)([^\n]*?\S)__/g, '<b>$1</b>');
  s = s.replace(/~~(?=\S)([^\n]*?\S)~~/g, '<s>$1</s>');
  // Single * or _ only around words, so snake_case and 2*3*4 stay as they are.
  s = s.replace(/(^|[^\w*])\*(?=\S)([^*\n]*?\S)\*(?![\w*])/g, '$1<i>$2</i>');
  s = s.replace(/(^|[^\w])_(?=\S)([^_\n]*?\S)_(?!\w)/g, '$1<i>$2</i>');
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => slots[Number(i)]);
}

const FENCE = /^(\s*)(```+|~~~+)\s*([\w+#.-]*)\s*$/;

/** Markdown -> Telegram HTML (b, i, s, code, pre, a, blockquote). */
export function mdToTelegramHtml (md) {
  const lines = String(md || '').replace(/\r\n?/g, '\n').split('\n');
  const out = [];
  let quote = [];
  let table = [];
  const flushQuote = () => {
    if (quote.length) out.push(`<blockquote>${quote.join('\n')}</blockquote>`);
    quote = [];
  };
  const flushTable = () => {
    if (table.length) out.push(`<pre>${escapeHtml(table.join('\n'))}</pre>`);
    table = [];
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = FENCE.exec(line);
    if (fence) {
      flushQuote();
      flushTable();
      const close = fence[2];
      const lang = fence[3];
      const body = [];
      for (i++; i < lines.length && !(lines[i].trim().startsWith(close[0].repeat(close.length)) && lines[i].trim().replace(/[`~]/g, '') === ''); i++) body.push(lines[i]);
      const code = escapeHtml(body.join('\n'));
      out.push(lang ? `<pre><code class="language-${escapeAttr(lang)}">${code}</code></pre>` : `<pre>${code}</pre>`);
      continue;
    }
    if (/^\s*\|.*\|\s*$/.test(line)) {
      flushQuote();
      if (!/^\s*\|[\s:|-]+\|\s*$/.test(line)) table.push(line.trim()); // drop the |---| separator row
      continue;
    }
    flushTable();
    const q = /^\s*>\s?(.*)$/.exec(line);
    if (q) {
      quote.push(inlineHtml(q[1]));
      continue;
    }
    flushQuote();
    const h = /^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$/.exec(line);
    if (h) {
      out.push(`<b>${inlineHtml(h[1])}</b>`);
      continue;
    }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
      out.push('──────');
      continue;
    }
    const li = /^(\s*)[-*+]\s+(.*)$/.exec(line);
    if (li) {
      out.push(`${li[1]}• ${inlineHtml(li[2])}`);
      continue;
    }
    out.push(inlineHtml(line));
  }
  flushQuote();
  flushTable();
  return out.join('\n').replace(/\n{3,}/g, '\n\n').trim();
}

/** Visible length as Telegram counts it (tags and entities do not count). */
export function visibleLength (html) {
  return String(html).replace(/<[^>]+>/g, '').replace(/&(lt|gt|amp|quot);/g, '_').length;
}

/** Splits text at the last good boundary (paragraph, line, sentence, word) before max chars. */
function cutAt (text, max) {
  if (text.length <= max) return [text, ''];
  const window = text.slice(0, max);
  for (const re of [/\n\n(?![\s\S]*\n\n)/, /\n(?![\s\S]*\n)/, /[.!?…](\s)(?![\s\S]*[.!?…]\s)/, /\s(?![\s\S]*\s)/]) {
    const m = re.exec(window);
    if (m && m.index > max * 0.3) {
      const at = m.index + m[0].length;
      return [text.slice(0, at).trimEnd(), text.slice(at).trimStart()];
    }
  }
  return [window, text.slice(max)];
}

/**
 * Markdown -> Telegram HTML messages, each within `limit` visible characters. Splits between
 * paragraphs where it can; a code block cut in two is closed and reopened in the next part.
 */
export function splitForTelegram (md, limit = TG_TEXT_LIMIT) {
  const src = String(md || '').replace(/\r\n?/g, '\n').trim();
  if (!src) return [];
  const budget = Math.max(200, limit - 96); // room for a reopened fence and markup
  const parts = [];
  let rest = src;
  let reopen = '';
  while (rest) {
    let [head, tail] = cutAt(reopen + rest, budget);
    reopen = '';
    // An odd number of fences: the cut is inside a code block.
    const fences = head.split('\n').filter((l) => FENCE.test(l));
    if (fences.length % 2 === 1) {
      const open = fences[fences.length - 1].trim();
      head = `${head}\n${open.match(/^(```+|~~~+)/)[1]}`;
      if (tail) reopen = open + '\n';
    }
    let html = mdToTelegramHtml(head);
    if (visibleLength(html) > limit) html = escapeHtml(head).slice(0, limit); // pathological markup: plain text
    if (html) parts.push(html);
    rest = tail;
  }
  return parts;
}
