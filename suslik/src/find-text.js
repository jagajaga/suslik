// SPDX-License-Identifier: AGPL-3.0-only

// Text side of universal search (find.js): normalisation, word stems found among the index's own words, keyboard
// layout swap, Unicode transliteration to Latin, Damerau–Levenshtein distance and the query syntax. Pure functions, no I/O.
import anyAscii from 'any-ascii';

export const WORD = /[\p{L}\p{N}]+/gu;

/**
 * Lowercase, accents off (every combining mark but the breve U+0306, which makes a letter of its own); the form both
 * the index and the query see. Diaereses go with the accents, so "ё" reads "е".
 */
export function fold (s) {
  return String(s ?? '').normalize('NFKD').replace(/[\u0300-\u0305\u0307-\u036f]/g, '').normalize('NFC').toLocaleLowerCase();
}

/** Folded words with their offsets in the original string (for highlights). */
export function wordsWithOffsets (s) {
  const src = String(s ?? '');
  const out = [];
  for (const m of src.matchAll(WORD)) out.push({ word: fold(m[0]), start: m.index, end: m.index + m[0].length });
  return out;
}

export function words (s) { return fold(s).match(WORD) || []; }

/** The length of the start two words share. */
export function commonPrefix (a, b) {
  let i = 0;
  while (i < a.length && i < b.length && a[i] === b[i]) i++;
  return i;
}

/**
 * The part of `word` its inflected siblings in the index share ("будущих" → "будущ", as the index also holds
 * "будущее", "будущем"; "assuming" → "assum"), for a prefix search that finds every form. No table of endings, one
 * length rule for every language: a sibling shares at least four letters with the word, the word goes on for at most
 * three letters after them and the sibling for at most two ("встретил" is not a form of "встреча"). The stem is the
 * shortest such shared start within one letter of the closest sibling's; the word itself when it has no sibling or is short.
 */
export function stemAmong (word, siblings) {
  if (word.length < 5) return word;
  const shared = [];
  for (const s of siblings) {
    if (s === word) continue;
    const c = commonPrefix(s, word);
    if (c >= 4 && word.length - c <= 3 && s.length - c <= 2 && c < word.length) shared.push(c);
  }
  if (!shared.length) return word;
  // At most one letter shorter than the closest sibling: "будущих" → "будущ" (будущие, будущее), not "буду" (будут).
  const closest = Math.max(...shared);
  return word.slice(0, Math.min(...shared.filter((c) => c >= closest - 1)));
}
/** Where a word's siblings are looked up: its first max(4, length − 3) letters. */
export const stemFloor = (word) => Math.max(4, word.length - 3);

/** The index's copy of a text: its folded words. */
export function indexText (s, max = Infinity) {
  return words(s).slice(0, max).join(' ');
}

// ------------------------------------------------------------------ keyboard layout (QWERTY ⇄ ЙЦУКЕН)

/**
 * The character each physical key types in the US QWERTY and Russian ЙЦУКЕН layouts, key by key (row by row, left to
 * right). Not a vocabulary: no word is in it, it maps key positions to characters (format data, like a code page),
 * so a word typed with the wrong layout on reads as meant. The apps keep the same table (DemoFind KEYS_EN/KEYS_RU).
 */
const KEY_POSITIONS = {
  en: "`qwertyuiop[]asdfghjkl;'zxcvbnm,.",
  ru: 'ёйцукенгшщзхъфывапролджэячсмитьбю',
};
const TO_RU = new Map([...KEY_POSITIONS.en].map((c, i) => [c, KEY_POSITIONS.ru[i]]));
const TO_EN = new Map([...KEY_POSITIONS.ru].map((c, i) => [c, KEY_POSITIONS.en[i]]));

/** "ghbdtn" → "привет", "руддщ" → "hello"; null when the word is not all in one layout. */
export function swapLayout (w) {
  const s = String(w).toLowerCase();
  if ([...s].every((c) => TO_RU.has(c)) && /[a-z]/.test(s)) return fold([...s].map((c) => TO_RU.get(c)).join(''));
  if ([...s].every((c) => TO_EN.has(c)) && /\p{Script=Cyrillic}/u.test(s)) return [...s].map((c) => TO_EN.get(c)).join('');
  return null;
}

// ------------------------------------------------------------------ transliteration

const ASCII_WORD = /^[a-z0-9]+$/;

/**
 * A word's Latin spelling by Unicode transliteration (any-ascii: "гриша" → "grisha", "Ελένη" → "eleni"), folded;
 * '' when the word is Latin already or has no Latin form. Latin words are matched to other scripts the other way
 * round, against the Latin spellings of the words the index holds (Find.expand), never by a letter table.
 */
export function latinOf (w) {
  const s = fold(w);
  if (!s || ASCII_WORD.test(s)) return '';
  const lat = fold(anyAscii(s)).replace(/[^a-z0-9]+/g, '');
  return lat && lat !== s ? lat : '';
}

/** Kept for callers: a word's spellings in another script ([] when it has none). */
export function transliterate (w) {
  const lat = latinOf(w);
  return lat ? [lat] : [];
}

/** Latin spellings of a name's words in other scripts, for the people index ("Гриша" → "grisha"). */
export function nameVariants (name) {
  const out = new Set();
  for (const w of words(name)) { const t = latinOf(w); if (t) out.add(t); }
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

/**
 * What each type is called in the apps (their group titles, in every UI language they ship: suslik-android
 * SusStrings / tr(), suslik-mac Localizable.xcstrings). UI strings: the apps show these words.
 */
export const TYPE_LABELS = {
  en: { person: 'People', folder: 'Folders', chat: 'Chats', meeting: 'Meetings', file: 'Files', note: 'Notes', inbox: 'Inbox', message: 'Messages', action: 'Actions' },
  ru: { person: 'Люди', folder: 'Папки', chat: 'Чаты', meeting: 'Встречи', file: 'Файлы', note: 'Заметки', inbox: 'Входящие', message: 'Сообщения', action: 'Действия' },
};

/**
 * The type a word names among `types`: the type id itself ("meeting"), or a case-insensitive prefix of the type's
 * own label in a UI language ("meet", "Встр", "p") that no other of `types` shares. null otherwise. The apps
 * (Mentions.swift, the Android picker) apply the same rule.
 */
export function typeNamed (word, types) {
  const w = fold(word).trim();
  if (!w) return null;
  if (types.includes(w)) return w;
  const hits = types.filter((t) => Object.values(TYPE_LABELS).some((l) => l[t] && fold(l[t]).startsWith(w)));
  return hits.length === 1 ? hits[0] : null;
}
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
 *   before:/after: date (YYYY, YYYY-MM, YYYY-MM-DD; after: from its start on, before: up to its start) · a bare YYYY-MM or YYYY-MM-DD · has:file (the type rule of typeNamed: has:f, has:файл)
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
        const ts = val.split(',').map((t) => typeNamed(t, FIND_TYPES)).filter(Boolean);
        if (ts.length) { for (const t of ts) if (!out.types.includes(t)) out.types.push(t); out.chips.push({ kind: 'type', value: ts.join(','), raw }); continue; }
      }
      if (key === 'has' && typeNamed(val, ['file'])) { out.hasFile = true; out.chips.push({ kind: 'has', value: 'file', raw }); continue; }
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
