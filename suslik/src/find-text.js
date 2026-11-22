// SPDX-License-Identifier: AGPL-3.0-only

// Text side of universal search (find.js): normalisation with Russian and English stems, keyboard-layout swap,
// Cyrillic⇄Latin transliteration, Damerau–Levenshtein distance and the query syntax. Pure functions, no I/O.
import snowball from 'snowball-stemmers';

const RU = snowball.newStemmer('russian');
const EN = snowball.newStemmer('english');

export const WORD = /[\p{L}\p{N}]+/gu;
const CYR = /^[\u0400-\u04ff]+$/;
const LAT = /^[a-z]+$/;

/** Lowercase, ё→е, accents off; the form both the index and the query see. */
export function fold (s) {
  return String(s ?? '').normalize('NFKD').replace(/[\u0300-\u0305\u0307-\u036f]/g, '').normalize('NFC')
    .toLocaleLowerCase('ru').replace(/ё/g, 'е');
}

/** Folded words with their offsets in the original string (for highlights). */
export function wordsWithOffsets (s) {
  const src = String(s ?? '');
  const out = [];
  for (const m of src.matchAll(WORD)) out.push({ word: fold(m[0]), start: m.index, end: m.index + m[0].length });
  return out;
}

export function words (s) { return fold(s).match(WORD) || []; }

/** Snowball stem for a Russian or English word; other scripts and numbers stay as they are. */
export function stem (w) {
  if (w.length < 3) return w;
  if (CYR.test(w)) return RU.stem(w);
  if (LAT.test(w)) return EN.stem(w);
  return w;
}

/** The index's copy of a text: every word followed by its stem when that differs. */
export function indexText (s, max = Infinity) {
  const out = [];
  for (const w of words(s)) {
    if (out.length >= max) break;
    out.push(w);
    const st = stem(w);
    if (st !== w) out.push(st);
  }
  return out.join(' ');
}

// ------------------------------------------------------------------ keyboard layout (QWERTY ⇄ ЙЦУКЕН)

const EN_KEYS = "`qwertyuiop[]asdfghjkl;'zxcvbnm,.";
const RU_KEYS = 'ёйцукенгшщзхъфывапролджэячсмитьбю';
const TO_RU = new Map([...EN_KEYS].map((c, i) => [c, RU_KEYS[i]]));
const TO_EN = new Map([...RU_KEYS].map((c, i) => [c, EN_KEYS[i]]));

/** "ghbdtn" → "привет", "руддщ" → "hello"; null when the word is not all in one layout. */
export function swapLayout (w) {
  const s = String(w).toLowerCase();
  if ([...s].every((c) => TO_RU.has(c)) && /[a-z]/.test(s)) return [...s].map((c) => TO_RU.get(c)).join('').replace(/ё/g, 'е');
  if ([...s].every((c) => TO_EN.has(c)) && /[а-яё]/.test(s)) return [...s].map((c) => TO_EN.get(c)).join('');
  return null;
}

// ------------------------------------------------------------------ transliteration

const C2L = {
  а: 'a', б: 'b', в: 'v', г: 'g', д: 'd', е: 'e', ж: 'zh', з: 'z', и: 'i', й: 'y', к: 'k', л: 'l', м: 'm', н: 'n', о: 'o',
  п: 'p', р: 'r', с: 's', т: 't', у: 'u', ф: 'f', х: 'kh', ц: 'ts', ч: 'ch', ш: 'sh', щ: 'shch', ъ: '', ы: 'y', ь: '', э: 'e', ю: 'yu', я: 'ya',
};
// Common alternatives of the same letters (Grisha / Grischa, Khabarov / Habarov, Yuri / Iouri…).
const C2L_ALT = { х: 'h', й: 'i', ю: 'ju', я: 'ja', ц: 'c', щ: 'sch', ж: 'j', ы: 'i', кс: 'x' };
const L2C = [
  ['shch', 'щ'], ['sch', 'щ'], ['yo', 'е'], ['zh', 'ж'], ['kh', 'х'], ['ts', 'ц'], ['ch', 'ч'], ['sh', 'ш'], ['yu', 'ю'], ['ya', 'я'],
  ['ju', 'ю'], ['ja', 'я'], ['ye', 'е'], ['iy', 'ий'], ['yi', 'ый'], ['ck', 'к'], ['ph', 'ф'], ['th', 'т'], ['ee', 'и'], ['oo', 'у'],
  ['a', 'а'], ['b', 'б'], ['c', 'к'], ['d', 'д'], ['e', 'е'], ['f', 'ф'], ['g', 'г'], ['h', 'х'], ['i', 'и'], ['j', 'й'], ['k', 'к'],
  ['l', 'л'], ['m', 'м'], ['n', 'н'], ['o', 'о'], ['p', 'п'], ['q', 'к'], ['r', 'р'], ['s', 'с'], ['t', 'т'], ['u', 'у'], ['v', 'в'],
  ['w', 'в'], ['x', 'кс'], ['y', 'ы'], ['z', 'з'],
];

/** Cyrillic → Latin (one main spelling, plus common alternatives); Latin → Cyrillic. [] for other words. */
export function transliterate (w) {
  const s = fold(w);
  if (CYR.test(s)) {
    const main = [...s].map((c) => C2L[c] ?? c).join('');
    const alt = [...s].map((c) => C2L_ALT[c] ?? C2L[c] ?? c).join('');
    return [...new Set([main, alt])].filter((x) => x && x !== s);
  }
  if (LAT.test(s)) {
    let out = '';
    for (let i = 0; i < s.length;) {
      const hit = L2C.find(([l]) => s.startsWith(l, i));
      if (!hit) { out += s[i++]; continue; }
      out += hit[1];
      i += hit[0].length;
    }
    const v = [out];
    if (out.endsWith('ы')) v.push(out.slice(0, -1) + 'й'); // Yuriy, Dmitriy → …й
    if (/[^аеиоуыэюя]ы/.test(out)) v.push(out.replace(/([^аеиоуыэюя])ы/g, '$1и'));
    return [...new Set(v)];
  }
  return [];
}

/** Spellings of a name in the other script, for the people index ("Гриша" → "grisha", "Greg" → "грег"). */
export function nameVariants (name) {
  const out = new Set();
  for (const w of words(name)) for (const t of transliterate(w)) out.add(t);
  return [...out];
}

// ------------------------------------------------------------------ typos

/** Damerau–Levenshtein (optimal string alignment) distance, giving up above `max`. */
export function damerau (a, b, max = 2) {
  if (a === b) return 0;
  if (Math.abs(a.length - b.length) > max) return max + 1;
  const n = a.length, m = b.length;
  let prev2 = null, prev = Array.from({ length: m + 1 }, (_, j) => j);
  for (let i = 1; i <= n; i++) {
    const cur = [i];
    let best = i;
    for (let j = 1; j <= m; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      let v = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost);
      if (prev2 && i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) v = Math.min(v, prev2[j - 2] + 1);
      cur.push(v);
      if (v < best) best = v;
    }
    if (best > max) return max + 1;
    prev2 = prev;
    prev = cur;
  }
  return prev[m];
}

/** Typos allowed for a word of this length: none up to 4 letters, 1 for 5–8, 2 from 9. */
export function typoBudget (w) {
  const n = [...w].length;
  return n >= 9 ? 2 : n >= 5 ? 1 : 0;
}

// ------------------------------------------------------------------ query syntax

const TYPES = {
  meeting: 'meeting', meetings: 'meeting', call: 'meeting', calls: 'meeting', file: 'file', files: 'file', doc: 'file', note: 'note',
  notes: 'note', person: 'person', people: 'person', contact: 'person', chat: 'chat', chats: 'chat', message: 'message',
  messages: 'message', msg: 'message', inbox: 'inbox', notification: 'inbox', folder: 'folder', folders: 'folder', action: 'action',
  actions: 'action', command: 'action', settings: 'action',
};
export const FIND_TYPES = ['person', 'folder', 'chat', 'meeting', 'file', 'note', 'inbox', 'message', 'action'];

/** "2026-11-03" / "2026-11" / "2026" → [start, end) in unix seconds (UTC), or null. */
export function dateRange (s) {
  const m = String(s).match(/^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?$/);
  if (!m) return null;
  const y = +m[1], mo = m[2] ? +m[2] - 1 : null, d = m[3] ? +m[3] : null;
  if (y < 1990 || y > 2100 || (mo != null && (mo < 0 || mo > 11)) || (d != null && (d < 1 || d > 31))) return null;
  const start = Date.UTC(y, mo ?? 0, d ?? 1) / 1000;
  const end = (d != null ? Date.UTC(y, mo, d + 1) : mo != null ? Date.UTC(y, mo + 1, 1) : Date.UTC(y + 1, 0, 1)) / 1000;
  return [start, end];
}

/**
 * The query: free words, "quoted phrases", -excluded words and the filters
 *   from:/with: person · in: folder · type:meeting|file|note|person|chat|message|inbox|folder|action (comma-separated)
 *   before:/after: date (YYYY, YYYY-MM, YYYY-MM-DD; after: from its start on, before: up to its start) · a bare YYYY-MM or YYYY-MM-DD · has:file
 * Unknown key:value tokens stay plain words. `chips` is what the apps show above the results.
 */
export function parseQuery (q) {
  const text = String(q ?? '').slice(0, 500);
  const out = { terms: [], phrases: [], exclude: [], types: [], people: [], folders: [], after: null, before: null, hasFile: false, chips: [], trailingSpace: /\s$/.test(text) };
  const re = /(-?)([a-zA-Z]+):("([^"]*)"?|\S*)|(-?)"([^"]*)"?|(\S+)/g;
  for (const m of text.matchAll(re)) {
    if (m[2] !== undefined) {
      const key = m[2].toLowerCase();
      const val = (m[4] ?? m[3]).trim();
      const raw = m[0];
      if (!val) { out.terms.push(...words(raw)); continue; }
      if (key === 'from' || key === 'with') { out.people.push(val); out.chips.push({ kind: 'person', value: val, raw }); continue; }
      if (key === 'in') { out.folders.push(val); out.chips.push({ kind: 'folder', value: val, raw }); continue; }
      if (key === 'type' || key === 'is') {
        const ts = val.toLowerCase().split(',').map((t) => TYPES[t]).filter(Boolean);
        if (ts.length) { for (const t of ts) if (!out.types.includes(t)) out.types.push(t); out.chips.push({ kind: 'type', value: ts.join(','), raw }); continue; }
      }
      if (key === 'has' && /^(file|files|attachment|attachments)$/i.test(val)) { out.hasFile = true; out.chips.push({ kind: 'has', value: 'file', raw }); continue; }
      if (key === 'before' || key === 'after') {
        const r = dateRange(val);
        if (r) {
          if (key === 'before') out.before = Math.min(out.before ?? Infinity, r[0]);
          else out.after = Math.max(out.after ?? -Infinity, r[0]);
          out.chips.push({ kind: key, value: val, raw });
          continue;
        }
      }
      out.terms.push(...words(raw));
      continue;
    }
    if (m[6] !== undefined) {
      const ws = words(m[6]);
      if (!ws.length) continue;
      if (m[5] === '-') out.exclude.push(...ws);
      else if (ws.length === 1) out.terms.push(ws[0]);
      else { out.phrases.push(ws.join(' ')); out.terms.push(...ws); }
      continue;
    }
    const tok = m[7];
    const r = /^\d{4}-\d{1,2}(-\d{1,2})?$/.test(tok) ? dateRange(tok) : null;
    if (r) {
      out.after = Math.max(out.after ?? -Infinity, r[0]);
      out.before = Math.min(out.before ?? Infinity, r[1]);
      out.chips.push({ kind: 'date', value: tok, raw: tok });
      continue;
    }
    if (tok.startsWith('-') && tok.length > 1) { out.exclude.push(...words(tok.slice(1))); continue; }
    out.terms.push(...words(tok));
  }
  out.terms = out.terms.slice(0, 12);
  return out;
}
