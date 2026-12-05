// SPDX-License-Identifier: AGPL-3.0-only

// The words the gateway sends to the apps are plain (ui-truth). The apps show server text as it is. Three guards over
// every source file's UI text, by the rules in tests/fixtures/ui-words.json (which tests/test_ui_words.py applies to the
// Python services): no jargon, no line break inside a sentence, no clock time or date formatted into a sentence (dates
// go next to it as epoch fields). What is allowed is listed in that file with its reason; an allowance nothing needs
// any more fails too.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { RULES, texts, findings, brokenLines } from './ui-text.js';
import { Sources } from '../src/sources.js';
import os from 'node:os';
import path from 'node:path';

const SRC = new URL('../src/', import.meta.url);
const SKIP = new Set(RULES.skip.map((s) => s.file));
const FILES = fs.readdirSync(SRC).filter((f) => f.endsWith('.js')).sort()
  .map((f) => ({ file: `suslik/src/${f}`, list: texts(fs.readFileSync(new URL(f, SRC), 'utf8')) }))
  .filter(({ file }) => !SKIP.has(file));
const say = (found) => found.map((x) => `${x.file}:${x.line} [${x.rule}] ${JSON.stringify(x.text.slice(0, 160))}`).join('\n');

test('the gateway\'s UI text has no jargon', () => {
  const found = FILES.flatMap(({ file, list }) => findings(file, list, 'terms'));
  assert.deepEqual(found, [], `Plain words in what the apps show (tests/fixtures/ui-words.json says why for each):\n${say(found)}`);
});

test('the gateway\'s UI text breaks no sentence across lines', () => {
  const found = FILES.flatMap(({ file, list }) => brokenLines(file, list));
  assert.deepEqual(found, [], `A line break inside a sentence:\n${say(found)}`);
});

test('the gateway\'s UI text carries no clock time or date', () => {
  const found = FILES.flatMap(({ file, list }) => findings(file, list, 'time'));
  assert.deepEqual(found, [], `A time or date formatted into text the apps show: send an epoch field instead.\n${say(found)}`);
});

test('every allowance for the gateway is still needed', () => {
  const rules = [...RULES.terms, ...RULES.time];
  const stale = RULES.allow.filter((a) => a.file.startsWith('suslik/src/')).filter((a) => {
    const f = FILES.find((x) => x.file === a.file);
    const r = a.rule === 'newline' ? RULES.newline : rules.find((x) => x.id === a.rule);
    return !f || !r || !f.list.some((t) => t.text.includes(a.text) && new RegExp(r.pattern, r.anyCase ? 'i' : '').test(t.text));
  });
  assert.deepEqual(stale, [], 'allowed but nothing needs it any more: drop it from tests/fixtures/ui-words.json');
});

test('no gateway file is skipped whole: an exemption is one allowlist line with its reason', () => {
  assert.deepEqual(RULES.skip, []);
});

// The scanner itself: each shape it must see, and each it must leave alone.
const rulesOf = (src) => {
  const list = texts(src);
  return [...findings('x.js', list, 'terms'), ...findings('x.js', list, 'time'), ...brokenLines('x.js', list)].map((x) => x.rule);
};

test('the scanner finds jargon, raw errors, dates and broken sentences in strings and templates', () => {
  assert.ok(rulesOf("throw new E(502, `Graph: answer ${r.status} from the graph`);").includes('the-graph'));
  assert.ok(rulesOf('reply.send({ error: `The bot is not reachable: ${e.message}` });').includes('raw-error'));
  assert.ok(rulesOf("const t = { label: `Live call ${new Date(x).toISOString().slice(0, 16)} started` };").includes('formatted-date'));
  assert.ok(rulesOf("const b = `sent at ${when} UTC, at 18:26 today`;").includes('clock'));
  assert.ok(rulesOf("const b = 'Settings: send {\"on\": true} to it';").includes('json'));
  assert.ok(rulesOf("const b = 'Notes go into memory when you\\nstart an import';").includes('newline'));
  assert.ok(rulesOf("const b = `its container is \\`${service}\\`, restart it`;").includes('container'));
});

test('the scanner leaves alone logs, comments, regexes, imports and short keys', () => {
  assert.deepEqual(rulesOf([
    "import { x } from './the graph namespace file.js';",
    '// the graph has episodes in a namespace at 12:00',
    '/* HTTP 503 from the graph */',
    "this.log(`graphs: ${view}: the graph answered HTTP ${r.status} at ${new Date().toISOString()}`);",
    "this.log?.(`files: the bot's file: ${e.message}`);",
    "console.error('the graph is down at 12:00 again');",
    "const re = /the graph \\d{2}:\\d{2} namespace/;",
    "const k = 'namespace';",
    "const two = 'Two parts.\\n\\nNot one sentence here.';",
  ].join('\n')), []);
});

// The answers, not only the source: what Memory ▸ a source sends. A clock time or date may reach the apps as text only
// in the fields kept for apps released before `state` (docs/API.md "Memory sources", Deprecated); every field added
// since carries epochs. A new field that formats a time in the host's zone fails here.
const DEPRECATED_TEXT = new Set(['oldest', 'newest', 'memory.schedule', 'backup.schedule', 'backup.newest',
  'backup.phones.backupDate', 'scope.value', 'scope.items', 'scope.rule', 'namespaces.detail', 'how', 'behind.text']);
const TIME = RULES.time.filter((r) => r.id !== 'formatted-date').map((r) => new RegExp(r.pattern));

function timeTexts (v, at = '') {
  if (typeof v === 'string') return TIME.some((re) => re.test(v)) ? [`${at}: ${JSON.stringify(v)}`] : [];
  if (Array.isArray(v)) return v.flatMap((x) => timeTexts(x, at));
  if (v && typeof v === 'object') {
    return Object.entries(v).flatMap(([k, x]) => (DEPRECATED_TEXT.has(at ? `${at}.${k}` : k) ? [] : timeTexts(x, at ? `${at}.${k}` : k)));
  }
  return [];
}

test('the sources answer sends times as epochs in every field but the deprecated ones', async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), 'ui-words-sources-'));
  const now = Date.parse('2026-12-05T14:00:00Z') / 1000;
  const last = { at: now - 3600, ok: true, running: false, message: '' };
  fs.writeFileSync(path.join(d, 'status.json'), JSON.stringify({ updated: now, sources: {
    telegram: { memory: { schedule: 'daily at 13:00', plan: { daily: [now - 600, now + 7200] }, last },
      backup: { schedule: 'daily at 12:00', plan: { daily: [now - 7200] }, last, newest: '2026-12-05' } },
    calendar: { backup: { schedule: 'every 30 minutes', plan: { every: 1800 }, last } } } }));
  const graphs = { enabled: true, get: async (view) => (view === 'health' ? { generatedAt: '2026-12-05T13:59:00Z', catalog: [
    { id: 'telegram', label: 'Telegram', status: 'ok', episodes: 10, oldest: '2020-01-01T00:00:00Z', newest: '2026-12-05T10:00:00Z', how: 'Fed daily.' },
    { id: 'calendar', label: 'Calendar', status: 'outside', episodes: 0, how: 'Read directly.' }] } : { items: [] }) };
  const all = (await new Sources({ dir: d, graphs, clock: () => now * 1000 }).list()).sources;
  const tg = all.find((x) => x.id === 'telegram');
  assert.deepEqual(tg.backup.plan, { daily: [now - 7200 + 86_400] }, 'the backup\'s run times: epochs, rolled to the next 24 hours');
  assert.equal(tg.backup.schedule, 'daily at 12:00', 'the old text stays for released apps');
  assert.deepEqual(all.find((x) => x.id === 'calendar').backup.plan, { every: 1800 });
  const found = all.flatMap((x) => timeTexts(x).map((f) => `${x.id} ${f}`));
  assert.deepEqual(found, [], 'a clock time or date as text in a field the apps read: send epochs');
});
