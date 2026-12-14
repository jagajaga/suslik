// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Vault, snippetOf } from '../src/notes.js';

function vaultWith (files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-search-'));
  for (const [rel, text] of Object.entries(files)) {
    fs.mkdirSync(path.join(root, path.dirname(rel)), { recursive: true });
    fs.writeFileSync(path.join(root, rel), text);
  }
  return root;
}

test('snippetOf: a dozen words around the first hit, hits marked, … where cut', () => {
  const body = 'One two three four five six seven eight nine ten. The invented Lighthouse meeting was long, and the next meeting is on Monday after the storm passes.';
  assert.equal(snippetOf(body, ['meet']), '…ten. The invented Lighthouse «meeting» was long, and the next «meeting» is…');
  assert.equal(snippetOf('A short meeting note.', ['meeting']), 'A short «meeting» note.');
  assert.equal(snippetOf('Meeting first, then the rest of the words in this rather long invented note body.', ['meeting']),
    '«Meeting» first, then the rest of the words in this rather long…', 'case-insensitive, no … before the start');
  assert.equal(snippetOf('Встреча с командой. Обсудили встречу и планы на неделю, потом ещё одна встреча.', ['встреч']),
    '«Встреча» с командой. Обсудили «встречу» и планы на неделю, потом ещё одна…');
  assert.equal(snippetOf('Nothing about it here, only other invented words in a row of more than twelve of them.', ['zebra']),
    'Nothing about it here, only other invented words in a row of…', 'no hit as written: the note\'s start');
  const far = `Meeting ${'filler '.repeat(40)}and the meeting again`;
  assert.match(snippetOf(far, ['meeting']), /^«Meeting» filler/, 'the first hit in any case, not the first in the query\'s case');
  assert.equal(snippetOf('premeeting is not a word start; meeting is', ['meeting']), '…not a word start; «meeting» is', 'a hit starts a word');
  assert.equal(snippetOf('a (b) [c] d+e', ['(b', 'd+']), 'a «(b») [c] «d+e»', 'terms are text, not patterns');
  assert.equal(snippetOf('', ['x']), '');
  assert.equal(snippetOf(undefined, ['x']), '');
});

test('search: every word must match, title hits first, one page at a time', async () => {
  const files = {};
  for (let i = 0; i < 7; i++) files[`Log/${i}.md`] = `# Log ${i}\n\nThe lamp was lit and the keeper wrote it down, entry ${i}.\n`;
  files['Lamp.md'] = `# Lamp\n\n${'How the invented device works, in many words. '.repeat(10)}\n`;
  files['Repeats.md'] = '# Repeats\n\nlamp lamp lamp lamp lamp lamp\n';
  for (let i = 0; i < 30; i++) files[`Other/${i}.md`] = `# Other ${i}\n\nNothing to see in note ${i}.\n`;
  files['Other.md'] = '# Other\n\nA keeper without a light.\n';
  const v = new Vault({ root: vaultWith(files) });
  await v.reindex();
  const first = v.search('lamp', { limit: 3 });
  assert.deepEqual(first.notes.slice(0, 2).map((n) => n.path), ['Repeats.md', 'Lamp.md'], 'a title hit outweighs one in the body');
  assert.equal(first.notes.length, 3);
  assert.equal(first.hasMore, true);
  assert.match(first.notes[2].snippet, /«lamp»/);
  const rest = v.search('lamp', { limit: 3, offset: 3 });
  const last = v.search('lamp', { limit: 3, offset: 6 });
  assert.equal(rest.hasMore, true);
  assert.equal(last.hasMore, false);
  const all = [...first.notes, ...rest.notes, ...last.notes].map((n) => n.path);
  assert.equal(all.length, 9);
  assert.equal(new Set(all).size, 9, 'pages do not overlap');
  assert.deepEqual(v.search('lamp keeper').notes.map((n) => n.path).sort(), Object.keys(files).filter((p) => p.startsWith('Log/')).sort(), 'both words');
  assert.deepEqual(v.search('kee').notes.length, 8, 'a word prefix');
  assert.deepEqual(v.search('').notes, []);
  assert.equal(v.search('lamp', { limit: '1' }).notes.length, 1);
  assert.equal(v.search('lamp', { limit: 'x', offset: -5 }).notes.length, 9, 'junk paging is the first page');
  assert.deepEqual(v.search('lamp', { offset: '1e30' }), { notes: [], hasMore: false }, 'past the end, however far');
});

/** Notes like the live vault: many small ones and some exported chats of a megabyte, all with a common word.
 * The words are drawn once into a 2 MB text and each note is a slice of it: drawing 40 MB a word at a
 * time took 4 s of CPU on its own, and under CI load (six test files at once) ran this test past its
 * 30 s timeout before a search was even timed. */
function bigVault ({ megabytes = true } = {}) {
  const syl = ['ka', 'lo', 'mi', 'ne', 'ru', 'sa', 'to', 'vi', 'ze', 'po'];
  let seed = 7;
  const rnd = () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648;
  const word = () => Array.from({ length: 2 + Math.floor(rnd() * 3) }, () => syl[Math.floor(rnd() * syl.length)]).join('');
  const parts = [];
  for (let len = 0; len < 2 * 1024 * 1024;) { const w = rnd() < 0.02 ? 'meeting' : word(); parts.push(w); len += w.length + 1; }
  const text = parts.join(' ');
  const slice = (size) => {
    const start = text.indexOf(' ', Math.floor(rnd() * (text.length - size - 64))) + 1;
    return text.slice(start, text.lastIndexOf(' ', start + size));
  };
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-search-big-'));
  for (let i = 0; i < 400; i++) {
    const body = slice((i < 40 && megabytes ? 1000 : 4) * 1024) + (i % 100 === 0 ? ' lighthousekeeper' : '');
    fs.mkdirSync(path.join(root, `d${i % 10}`), { recursive: true });
    fs.writeFileSync(path.join(root, `d${i % 10}`, `n${i}.md`), `# Note ${i}\n\n${body}\n`);
  }
  return root;
}

/** The fastest of `n` runs of `fn`, in ms, and its last answer (SUSLIK_PERF_BUDGETS=1 only). Stops after 3 s in all. */
function fastest (fn, n = 25) {
  let best = Infinity;
  let r;
  const start = process.hrtime.bigint();
  for (let i = 0; i < n && Number(process.hrtime.bigint() - start) / 1e6 < 3000; i++) {
    const t0 = process.hrtime.bigint();
    r = fn();
    best = Math.min(best, Number(process.hrtime.bigint() - t0) / 1e6);
  }
  return { r, ms: best };
}

/** What `fn` asks of the vault's index: the SQL of each statement it runs, and the rows those return. Counts, the same
 * on any machine however busy. */
function queries (v, fn) {
  let rows = 0;
  const sql = [];
  const prepare = v.db.prepare;
  v.db.prepare = (text) => {
    const st = prepare.call(v.db, text);
    return {
      get: (...a) => { sql.push(text); const r = st.get(...a); if (r) rows++; return r; },
      all: (...a) => { sql.push(text); const r = st.all(...a); rows += r.length; return r; },
    };
  };
  try { fn(); } finally { delete v.db.prepare; }
  return { rows, sql: [...new Set(sql)] };
}

/** The statements of `sql` that search the full-text index. Each must rank ids and nothing else: an excerpt
 * (snippet(), highlight()), a text column or a join in it is made for every match before LIMIT cuts the page. */
function rankedOnly (sql) {
  const matching = sql.filter((s) => /\bMATCH\b/i.test(s));
  assert.ok(matching.length >= 1, `no statement searched the index: ${sql.join(' | ')}`);
  for (const s of matching) {
    const cols = s.match(/^\s*SELECT\s+([\s\S]*?)\s+FROM\s/i)?.[1] ?? '';
    assert.match(cols, /^rowid(\s+AS\s+\w+)?$/i, `the search's ranked query returns ids only, not ${cols}: ${s}`);
    assert.doesNotMatch(s, /\b(snippet|highlight)\s*\(|\bJOIN\b/i, `no excerpt or join for every match: ${s}`);
    assert.match(s, /\bLIMIT\b/i, `the ranked query stops at a page: ${s}`);
  }
}

// What this guards (#9): a search made FTS5's snippet() in the ranked query, an excerpt of every match before LIMIT,
// tokenizing whole megabyte notes: seconds on the live vault, while ranking alone takes a few ms. It is checked by
// what the search asks of the index, not by a clock: the statement that matches and ranks returns ids only (no
// snippet(), highlight(), text or join, each of which is made for every match), and only the page's rows are read
// to make excerpts. A clock failed on a busy CI box (14 Dec: 358 ms against 1.5 ms of ranking, the box at load 170
// on 20 cores), however it was compared. Times are printed; the fixed budgets (300 ms, 100 ms) are for a quiet
// machine: SUSLIK_PERF_BUDGETS=1.
test('search: a common word in every note ranks ids only and reads one page of rows, not an excerpt of every match; a rare one too', async (t) => {
  // The megabyte notes matter only to the clock (SUSLIK_PERF_BUDGETS=1): what the search asks of the index is the same
  // for 4 KB notes, and building and indexing 40 MB took this test past node's 30 s limit on a busy CI box (main,
  // 14 Dec, run 49265603346: 1.4 s on a quiet machine).
  const budgets = process.env.SUSLIK_PERF_BUDGETS === '1';
  const root = bigVault({ megabytes: budgets });
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const v = new Vault({ root });
  await v.reindex();
  const common = v.search('meeting');
  assert.equal(common.notes.length, 30);
  assert.equal(common.hasMore, true);
  assert.ok(common.notes.every((n) => /«meeting»/.test(n.snippet)), 'each row shows where it matched');
  assert.equal(v.search('meeting', { limit: 500 }).notes.length, 100, 'at most 100 a page');
  // Only the page becomes rows with excerpts: the 31 ids ranked, then (at most) a note and a body for each of the 30
  // shown. Excerpts of every match read a row per match: 400 here.
  const commonAsked = queries(v, () => v.search('meeting'));
  rankedOnly(commonAsked.sql);
  assert.ok(commonAsked.rows <= 31 + 30 + 30, `rows read for one page of a word every note has: ${commonAsked.rows}`);
  const rare = v.search('lighthousekeeper');
  assert.equal(rare.notes.length, 4);
  const rareAsked = queries(v, () => v.search('lighthousekeeper'));
  rankedOnly(rareAsked.sql);
  assert.ok(rareAsked.rows <= 4 + 4 + 4, `rows read for a word four notes have: ${rareAsked.rows}`);
  const once = (fn) => { const t0 = process.hrtime.bigint(); fn(); return Number(process.hrtime.bigint() - t0) / 1e6; };
  t.diagnostic(`common word: ${once(() => v.search('meeting')).toFixed(1)} ms, rare word: ${once(() => v.search('lighthousekeeper')).toFixed(1)} ms`);
  if (budgets) {
    const c = fastest(() => v.search('meeting'));
    const r = fastest(() => v.search('lighthousekeeper'));
    assert.ok(c.ms < 300, `common word: ${c.ms.toFixed(1)} ms`);
    assert.ok(r.ms < 100, `rare word: ${r.ms.toFixed(1)} ms`);
  }
});
