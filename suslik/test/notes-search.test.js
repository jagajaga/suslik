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
function bigVault () {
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
    const body = slice((i < 40 ? 1000 : 4) * 1024) + (i % 100 === 0 ? ' lighthousekeeper' : '');
    fs.mkdirSync(path.join(root, `d${i % 10}`), { recursive: true });
    fs.writeFileSync(path.join(root, `d${i % 10}`, `n${i}.md`), `# Note ${i}\n\n${body}\n`);
  }
  return root;
}

test('search: a common word over megabyte notes answers its first page within 300 ms, a rare one within 100 ms', async (t) => {
  const root = bigVault();
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const v = new Vault({ root });
  await v.reindex();
  const time = (q) => {
    const t0 = process.hrtime.bigint();
    const r = v.search(q);
    return { r, ms: Number(process.hrtime.bigint() - t0) / 1e6 };
  };
  time('meeting'); // warm the page cache
  const common = time('meeting');
  assert.equal(common.r.notes.length, 30);
  assert.equal(common.r.hasMore, true);
  assert.ok(common.r.notes.every((n) => /«meeting»/.test(n.snippet)), 'each row shows where it matched');
  assert.ok(common.ms < 300, `common word: ${common.ms.toFixed(1)} ms`);
  assert.equal(v.search('meeting', { limit: 500 }).notes.length, 100, 'at most 100 a page');
  const rare = time('lighthousekeeper');
  assert.equal(rare.r.notes.length, 4);
  assert.ok(rare.ms < 100, `rare word: ${rare.ms.toFixed(1)} ms`);
});
