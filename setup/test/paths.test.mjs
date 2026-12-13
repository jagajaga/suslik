// SPDX-License-Identifier: AGPL-3.0-only
// Menu paths are made one way: menu() in src/paths.js, which the page keeps whole on screen (e2e/visual.spec.mjs
// measures it at 320 and 360). A path typed as a literal ▸ would not be known to it and could break inside.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { findPath, knownPaths, menu, SEP } from '../src/paths.js';
import { APP_CONNECTIONS, APP_SECRETS, KEY_GROUPS } from '../src/keys.js';
import { APP_BACKUPS } from '../src/backups.js';
import '../src/ai.js';
import '../src/cloud.js';
import '../src/done.js';

const SRC = join(import.meta.dirname, '..', 'src');

test('every menu path in the page source is made by menu(), none typed with a literal ▸', () => {
  const found = [];
  // other tests write entry files into src/ for a moment (zz-*.js, bundle-all.test.mjs): not page source
  for (const name of readdirSync(SRC).filter((f) => f.endsWith('.js') && f !== 'paths.js' && !f.startsWith('zz-'))) {
    let source;
    try { source = readFileSync(join(SRC, name), 'utf8'); } catch (e) { if (e.code === 'ENOENT') continue; throw e; }
    source.split('\n').forEach((text, i) => {
      const code = text.replace(/^\s*\/\/.*$/, '').replace(/\s\/\/\s.*$/, '');
      if (code.includes('▸')) found.push(`${name}:${i + 1}: ${text.trim()}`);
    });
  }
  assert.deepEqual(found, []);
});

test('menu() writes the path as before and remembers it; findPath finds the longest at the first place', () => {
  assert.equal(SEP, ' ▸ ');
  assert.equal(APP_SECRETS, 'Settings ▸ Secrets');
  assert.equal(APP_CONNECTIONS, 'Settings ▸ Connections');
  assert.equal(APP_BACKUPS, 'Settings ▸ Backups');
  const all = knownPaths();
  for (const p of [APP_SECRETS, APP_CONNECTIONS, APP_BACKUPS, 'Settings ▸ Connections ▸ Gmail and Calendar',
    'WhatsApp ▸ Settings ▸ Chats ▸ Chat backup ▸ End-to-end encrypted backup']) {
    assert.ok(all.includes(p), p);
  }
  const text = 'Then connect it in the Suslik app: Settings ▸ Connections ▸ Gmail and Calendar. Or Settings ▸ Secrets.';
  const [s, e] = findPath(text);
  assert.equal(text.slice(s, e), 'Settings ▸ Connections ▸ Gmail and Calendar');
  const [s2, e2] = findPath(text, e);
  assert.equal(text.slice(s2, e2), APP_SECRETS);
  assert.equal(findPath('no path here'), null);
  assert.equal(menu('A', 'B'), 'A ▸ B');
});

test('every ▸ in a text the page shows belongs to a path menu() made', () => {
  const texts = JSON.stringify(KEY_GROUPS);
  const paths = knownPaths();
  for (const m of texts.matchAll(/▸/g)) {
    assert.ok(paths.some((p) => {
      for (let i = texts.indexOf(p); i >= 0; i = texts.indexOf(p, i + 1)) if (i <= m.index && m.index < i + p.length) return true;
      return false;
    }), texts.slice(m.index - 30, m.index + 30));
  }
});
