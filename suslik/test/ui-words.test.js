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
