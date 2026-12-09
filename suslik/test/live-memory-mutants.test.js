// SPDX-License-Identifier: AGPL-3.0-only
// Every guard of the live call's memory can fail: each mutant copies src/ (inside the package, so its dependencies
// resolve), breaks one rule in the copy, and the guard that holds that rule must then fail.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { guards } from './live-memory-guards.js';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

const MUTANTS = [
  ['the search uses the question, the last minute of the transcript and the people', 'live-memory.js', 'const recent = catchUpWindow(segments).segments.map', 'const recent = segments.map'],
  ['the search uses the question, the last minute of the transcript and the people', 'live-memory.js', 'const terms = [...new Set([...people, ...words])]', 'const terms = [...new Set([...words])]'],
  ['the search uses the question, the last minute of the transcript and the people', 'live-memory.js', '    if (!count.has(k) && isCommon(w)) continue;\n', ''],
  ['the search uses the question, the last minute of the transcript and the people', 'live-memory.js', 'return n / this.total.n > COMMON_SHARE;', 'return false;'],
  ['a slow source does not hold the question past its box', 'live-memory.js', 'pack ? within(pack, box)', 'pack ? within(pack, 1e9)'],
  ['one search per question per call, a late answer kept for the next', 'live-memory.js', 'if (hit && this.now() - hit.at < this.cacheMs) return hit.promise;', ''],
  ['the cache expires', 'live-memory.js', 'if (hit && this.now() - hit.at < this.cacheMs) return hit.promise;', 'if (hit) return hit.promise;'],
  ["a question whose search is late falls back on the call's last pack", 'live-memory.js', 'if (pack) c.lastPack = pack;', ''],
  ['the lookups only read', 'live-memory.js', "ms('GET', `/v1/people/${encodeURIComponent(pid)}`)", "ms('POST', `/v1/people/${encodeURIComponent(pid)}`)"],
  ['people get rich briefs, and a name said in the call gets one', 'live-memory.js', "if (dossier.summary) out.who = dossier.summary;", ''],
  ['people get rich briefs, and a name said in the call gets one', 'live-memory.js', 'out.open = [...(out.open || []), ...items].slice(0, 6);', ''],
  ['people get rich briefs, and a name said in the call gets one', 'live-memory.js', '      this.brief(sid, { name: n }).catch(() => {});\n', ''],
  ['the bot is told when memory has nothing', 'live-memory.js', 'Memory found nothing for this question', 'Nothing'],
  ["the records go into the bot's turn", 'live.js', "${memory ? `${memory}\\n\\n` : ''}", ''],
];

for (const [guard, file, from, to] of MUTANTS) {
  test(`mutant: ${guard} (${file}: ${from.slice(0, 40)}…)`, async () => {
    assert.ok(guards[guard], `no guard named ${guard}`);
    const dir = fs.mkdtempSync(path.join(PKG, '.mutant-'));
    try {
      fs.cpSync(path.join(PKG, 'src'), path.join(dir, 'src'), { recursive: true });
      const target = path.join(dir, 'src', file);
      const text = fs.readFileSync(target, 'utf8');
      assert.equal(text.split(from).length, 2, `the mutant's text is in src/${file} once: ${from}`);
      fs.writeFileSync(target, text.replace(from, to));
      const url = (f) => pathToFileURL(path.join(dir, 'src', f)).href;
      const mod = { ...(await import(url('live-memory.js'))), ...(await import(url('live.js'))) };
      await assert.rejects(Promise.resolve().then(() => guards[guard](mod)), `the guard "${guard}" fails with the rule broken`);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
}
