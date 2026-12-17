// SPDX-License-Identifier: AGPL-3.0-only
// Every guard of folder suggestions can fail: each mutant copies src/ (inside the package, so its dependencies
// resolve), breaks one rule in the copy of src/folders.js, and the guard that holds that rule must then fail.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { guards } from './folder-suggest-guards.js';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

const MUTANTS = [
  ['one suggestion per chat from the review', 'if (best.has(id) && best.get(id).score >= score) continue;', ''],
  ['one open suggestion per chat in the store', 'if (open.length && !(', 'if (false && !('],
  ['a chat is shown once even over old duplicate rows', '|| shown.has(c.id)', ''],
  ['nothing below the confidence threshold', "!(score >= min)) continue;", '!(score >= 0)) continue;'],
  ['a digest series is never filed by topic', 'if (stem && !series) continue;', ''],
  ['a digest series follows the owner\'s own filing', 'const byHand = tally((l) => l.score >= 1);', 'const byHand = [];'],
  ['a dismissed chat is never suggested again', '(!want || want.has(c.id)) && !declined.has(c.id)', '(!want || want.has(c.id))'],
  ['the review sees folder descriptions, the chats in them and the chat\'s content', "${f.kind ? ` [${f.kind}]` : ''}${f.description ? ` (${clip(f.description, 160)})` : ''}", "${f.kind ? ` [${f.kind}]` : ''}"],
  ['the review sees folder descriptions, the chats in them and the chat\'s content', "${shown || 'none yet'}", 'none yet'],
  ['each suggestion carries its reason', "score: p.score, why: p.why, source: p.source });\n      }\n      if (picks", "score: p.score, source: p.source });\n      }\n      if (picks"],
  ['a chat that has its folder is left there', ' && !this.foldersOf(c.id).length);', ');'],
  ['a chat that has its folder is left there', "if (this.foldersOf(chatId).length) { this.markAssessed(chatId, digest.title); return []; } // it has its folder", ''],
  ['resuggest replaces the old open suggestions once', 'const picks = await this.review(userId, null, { dry: true });', 'let picks = []; try { picks = await this.review(userId, null, { dry: true }); } catch {}'],
  ['resuggest replaces the old open suggestions once', "WHERE folder_suggestions.status = 'stale'", "WHERE 0"],
  ['a new folder that means an existing one files into it', 'answer = await this.sameAsExisting(userId, answer, refs);', ''],
  ['a merge only of folders that share their chats', '!shared || shared < MERGE_OVERLAP * from.length', '!shared && false'],
  ['every suggestion has a reason, whatever its kind', 'if (p.why) return p.why;', "return p.why || '';"],
];

for (const [guard, from, to] of MUTANTS) {
  test(`mutant: ${guard} (${from.slice(0, 40)}…)`, async () => {
    assert.ok(guards[guard], `no guard named ${guard}`);
    const dir = fs.mkdtempSync(path.join(PKG, '.mutant-'));
    try {
      fs.cpSync(path.join(PKG, 'src'), path.join(dir, 'src'), { recursive: true });
      const file = path.join(dir, 'src', 'folders.js');
      const text = fs.readFileSync(file, 'utf8');
      assert.equal(text.split(from).length, 2, `the mutant's text is in src/folders.js once: ${from}`);
      fs.writeFileSync(file, text.replace(from, to));
      const url = (f) => pathToFileURL(path.join(dir, 'src', f)).href;
      const { openDb, Store } = await import(url('db.js'));
      const mod = await import(url('folders.js'));
      await assert.rejects(Promise.resolve().then(() => guards[guard]({ ...mod, openDb, Store })), `the guard "${guard}" fails with the rule broken`);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
}
