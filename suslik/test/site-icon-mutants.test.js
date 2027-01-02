// SPDX-License-Identifier: AGPL-3.0-only
// Every guard of the site icon fetch can fail: each mutant copies src/ (inside the package, so its dependencies
// resolve), breaks one rule in the copy, and the guard that holds that rule must then fail.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { guards } from './site-icon-guards.js';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const S = 'site-icon.js';

const MUTANTS = [
  ['only the name of a public site is asked, never an address, a port or a user', S, ' || isIP(name)', ''],
  ['only the name of a public site is asked, never an address, a port or a user', S, "!name.includes('.')", 'false'],
  ['only the name of a public site is asked, never an address, a port or a user', S, ' || /[\\s/\\\\:@?#%[\\]]/.test(h)', ''],
  ['a name that leads to an inside address is not connected to', S, '|| !found.every((a) => isPublicAddress(a.address, a.family))', ''],
  ['a name that leads to an inside address is not connected to', S, 'found.every(', 'found.some('],
  ['a name that leads to an inside address is not connected to', S, '!found?.length || ', ''],
  ['a name that leads to an inside address is not connected to', 'mcp-check.js', "['169.254.0.0', 16], ", ''],
  ['a name that leads to an inside address is not connected to', 'mcp-check.js', "['::', 3], ", ''],
  ['a name that leads to an inside address is not connected to', 'mcp-check.js', ", ['2002::', 16]", ''],
  // The lookup checked once and its answer kept: a name that changes afterwards gets through.
  ['a name that changes its address between two connections is checked at each', S, '    if (err) return done(err);\n', '    if (err) return done(err);\n    if (publicLookup.seen?.has(name)) return done(null, options?.all ? found : found[0].address, found[0].family);\n    (publicLookup.seen ??= new Set()).add(name);\n'],
  ['a redirect is checked like the first address', S, "u.protocol !== 'https:' || ", ''],
  ['a redirect is checked like the first address', S, 'u.port || ', ''],
  ['a redirect is checked like the first address', S, 'u.username || u.password || ', ''],
  ['a redirect is checked like the first address', S, 'const u = publicSite(url, from);', 'const u = new URL(url, from);'],
  ['a redirect is checked like the first address', S, 'hop <= HOPS', 'hop <= 50'],
  ['an icon link is checked like the first address', S, "const url = publicSite(at.href.replace(/&amp;/g, '&').trim(), base);", 'const url = new URL(at.href, base);'],
  ['an endless page is read only at its start, a big icon not at all', S, 'if (size > max) end(cut ? whole() : null);', ''],
  ['an endless page is read only at its start, a big icon not at all', S, 'end(cut ? whole() : null)', 'end(whole())'],
  ['a site that never finishes is given up in time', S, 'AbortSignal.timeout(this.timeoutMs)', 'new AbortController().signal'],
  ['a site gets no cookie back and learns nothing of who asks', S, "'accept-encoding': 'identity',", "'accept-encoding': 'identity', referer: u.href,"],
  ['a site gets no cookie back and learns nothing of who asks', S, 'agent: false, lookup', 'rejectUnauthorized: false, agent: false, lookup'],
  ['only a picture by its bytes is taken, whatever the site calls it', S, '  if (!type) return null;\n', ''],
  ['a picture with too many pixels is not opened', S, '{ limitInputPixels: PIXELS }', '{}'],
  ['a packed answer is not unpacked', S, " || (res.headers['content-encoding'] || 'identity') !== 'identity'", ''],
  ['nothing of the site\'s file leaves but its pixels', S, '.png().toBuffer(', '.keepMetadata().png().toBuffer('],
  ['a host is asked once however many want it, and four sites at a time', S, 'if (!this.loading.has(name)) this', 'this'],
  ['a host is asked once however many want it, and four sites at a time', S, 'const SITES_AT_ONCE = 4;', 'const SITES_AT_ONCE = 40;'],
  ['what was found is kept, and that nothing was found too', S, 'if (kept && this.now()', 'if (kept?.png && this.now()'],
  ['what was found is kept, and that nothing was found too', S, 'png ??= kept?.png ?? null;', ''],
  ['what was found is kept, and that nothing was found too', S, '(kept.png ? HIT_MS : MISS_MS)', 'HIT_MS'],
  ['the kept icons stay under their size, the oldest go first', S, 'if (this.used > this.keepBytes) await', 'if (false) await'],
  ['the kept icons stay under their size, the oldest go first', S, 'a.at - b.at)) {', 'b.at - a.at)) {'],
];

test('every guard has a mutant', () => {
  assert.deepEqual(Object.keys(guards).filter((g) => !MUTANTS.some(([name]) => name === g)), []);
});

for (const [guard, name, from, to] of MUTANTS) {
  test(`mutant: ${guard} (${from.trim().slice(0, 50)})`, async () => {
    assert.ok(guards[guard], `no guard named ${guard}`);
    const dir = fs.mkdtempSync(path.join(PKG, '.mutant-'));
    try {
      fs.cpSync(path.join(PKG, 'src'), path.join(dir, 'src'), { recursive: true });
      const file = path.join(dir, 'src', name);
      const text = fs.readFileSync(file, 'utf8');
      assert.equal(text.split(from).length, 2, `the mutant's text is in src/${name} once: ${from}`);
      fs.writeFileSync(file, text.replace(from, () => to));
      const mod = await import(pathToFileURL(path.join(dir, 'src', S)).href);
      await assert.rejects(Promise.resolve().then(() => guards[guard](mod)), `the guard "${guard}" fails with the rule broken`);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
}
