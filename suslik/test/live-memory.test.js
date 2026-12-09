// SPDX-License-Identifier: AGPL-3.0-only
// The live call's memory (src/live-memory.js): what is searched for a question, the time box, the per-call cache, the
// people's briefs and the records block the bot reads. The guards are in live-memory-guards.js (mutants check them).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as memory from '../src/live-memory.js';
import * as live from '../src/live.js';
import { guards, PACK } from './live-memory-guards.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const mod = { ...memory, ...live };

for (const [name, guard] of Object.entries(guards)) test(`guard: ${name}`, () => guard(mod));

test('within: the value, the error, or a timeout', async () => {
  assert.deepEqual(await memory.within(Promise.resolve(3), 50), { ok: true, value: 3 });
  assert.equal((await memory.within(Promise.reject(new Error('x')), 50)).ok, false);
  assert.deepEqual(await memory.within(new Promise(() => {}), 10), { ok: false, timeout: true });
});

test('keywords: numbers kept, short words and the filler his notes name dropped, most frequent first', () => {
  const filler = (w) => w === 'with' || w === 'fine';
  assert.deepEqual(memory.keywords('the pilot pilot costs 40 and Q3 is fine with бюджет', 6, filler), ['pilot', 'costs', '40', 'Q3', 'бюджет']);
});

test('a quick action searches by the call\'s title, the people and the last minute', () => {
  const q = memory.retrievalQuery({ question: 'Action items', action: 'actions', title: 'Northwind sync', segments: [{ seq: 1, speaker: 'them', t0: 0, t1: 3, text: 'invoice overdue' }], names: ['Ann Lee'] });
  assert.equal(q.question, 'Northwind sync');
  assert.deepEqual(q.terms, ['Ann Lee', 'invoice', 'overdue']);
});

test('trimPack keeps the findings: no title, reading notes or timing', () => {
  const t = memory.trimPack(PACK);
  assert.match(t, /^## Passages\n▸ \[Gmail/);
  assert.doesNotMatch(t, /Evidence for|Gathered|written in|ask: 2\.9s/);
  assert.equal(memory.passageCount(t), 2);
  assert.ok(memory.trimPack(`## P\n${'▸ [a] 2026\n    x\n'.repeat(1000)}`, 500).length <= 500);
});

test('mentionedNames: whole names, or a first name only one known person has', () => {
  const known = ['Ann Lee', 'Ann Smith', 'Boris Petrov', 'Ed'];
  assert.deepEqual(memory.mentionedNames('so Ann said, and Boris agreed; Ann Lee too', known), ['Ann Lee', 'Boris Petrov']);
  assert.deepEqual(memory.mentionedNames('Edward and edge', known), []);
});

test('the records block is capped and names its sources in plain words', () => {
  const t = memory.contextText({ pack: 'x'.repeat(10_000) }, 1000);
  assert.ok(t.length <= 1000);
  assert.equal(memory.sourceLabel({ kind: 'email', title: 'NDA', date: '2026-12-03' }), 'email "NDA" 3 Dec 2026');
  assert.equal(memory.sourceLabel({ kind: 'meeting', title: 'Q3 review', date: '2026-11-12' }), 'meeting "Q3 review" 12 Nov 2026');
  assert.equal(memory.day('2026-02-30'), '2 Mar 2026');   // what Date makes of it; a real date reads as CLDR writes it
  assert.equal(memory.day('nope'), '');
});

test('the start briefs the invited people inside their box; a slow one is named only', async () => {
  const m = new memory.LiveMemory({ graphs: { enabled: true, get: (v, q) => new Promise((r) => setTimeout(() => r({ nodes: [] }), q.to === 'Slow' ? 300 : 0)) }, briefMs: 50 });
  const t0 = Date.now();
  const got = await m.startBriefs('c', [{ name: 'Slow', email: 's@x.example' }, { name: 'Fast' }]);
  assert.ok(Date.now() - t0 < 250);
  assert.deepEqual(got[0], { name: 'Slow', email: 's@x.example' });
});

test('guard: src/live-memory.js only reads: no model, no writes, no dossier builds', () => {
  const code = fs.readFileSync(path.join(HERE, '../src/live-memory.js'), 'utf8').replace(/\/\/.*$/gm, '').replace(/\/\*[\s\S]*?\*\//g, '');
  assert.doesNotMatch(code, /'(POST|PUT|PATCH|DELETE)'|\.get\(this\.userId|dossiers\??\.get\(|\.build\(|askModel|oc\.request|chat\.send|add_memory|INSERT|UPDATE |writeFile/);
  for (const m of code.matchAll(/\bms\('(\w+)'/g)) assert.equal(m[1], 'GET');
});
