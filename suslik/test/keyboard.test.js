// SPDX-License-Identifier: AGPL-3.0-only
// Wrong-layout reading from the OS's keyboard data (keyboard.js): the parsing of xkbcli's keymap and keysymdef.h on
// a recorded excerpt, and, where this machine has XKB (the gateway image does), the real thing.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import { KEYSYMS_FILE, compileKeymap, keyboardSwap, keysymChar, layoutMaps, parseKeymap, parseKeysyms, swapWith } from '../src/keyboard.js';
import { KEYMAP, KEYSYMS } from './fixtures/xkb-us-ru.js';

const fixture = (layouts = ['us', 'ru'], opts = {}) => keyboardSwap(layouts, { compile: () => KEYMAP, keysymsText: () => KEYSYMS, ...opts });

test('keysyms: the character from keysymdef.h, or XKB\'s Unicode forms', () => {
  const ks = parseKeysyms(KEYSYMS);
  assert.equal(ks.get('Cyrillic_shcha'), 'щ');
  assert.equal(ks.get('grave'), '`');
  assert.equal(keysymChar('Cyrillic_pe', ks), 'п');
  assert.equal(keysymChar('U0439', ks), 'й');
  assert.equal(keysymChar('0x1000439', ks), 'й');
  assert.equal(keysymChar('NoSymbol', ks), '');
});

test('keymap: each key\'s symbols per layout and level', () => {
  const km = parseKeymap(KEYMAP);
  assert.deepEqual(km.get('AC05'), [['g', 'G'], ['Cyrillic_pe', 'Cyrillic_PE']]);
  assert.deepEqual(km.get('AB10'), [['slash', 'question'], ['period', 'comma']]);
  const [us, ru] = layoutMaps(km, parseKeysyms(KEYSYMS), 2);
  assert.equal(us.pos.get('g'), 'AC05/0');
  assert.equal(ru.char.get('AC05/0'), 'п');
  assert.equal(ru.pos.get('.'), 'AB10/0', 'a character typed on two levels: the lower one');
});

test('swap: a word typed on the other layout\'s keys, both ways', () => {
  const swap = fixture();
  assert.deepEqual(swap('ghbdtn'), ['привет']);
  assert.deepEqual(swap('GHBDTN'), ['привет'], 'case does not matter');
  assert.deepEqual(swap('руддщ'), ['hello']);
  assert.deepEqual(swap('ghbdtn1'), ['привет1'], 'keys both layouts share stay as they are');
  assert.deepEqual(swap('help'), [], 'a key the excerpt does not have (p): not all on one layout\'s keys');
  assert.deepEqual(swap('111'), [], 'the same in every layout: nothing to read');
  assert.deepEqual(swap('xyz'), [], 'keys the layouts do not have');
  assert.deepEqual(swapWith([], 'ghbdtn'), []);
});

test('swap: off without two layouts, and off (logged once) without XKB', () => {
  let compiled = 0;
  assert.deepEqual(fixture([], { compile: () => { compiled++; return KEYMAP; } })('ghbdtn'), []);
  assert.deepEqual(fixture(['us'], { compile: () => { compiled++; return KEYMAP; } })('ghbdtn'), []);
  assert.equal(compiled, 0);
  const logs = [];
  const broken = keyboardSwap(['us', 'ru'], { compile: () => { throw new Error('spawn xkbcli ENOENT'); }, log: (m) => logs.push(m) });
  assert.deepEqual(broken('ghbdtn'), []);
  assert.deepEqual(broken('ghbdtn'), []);
  assert.equal(logs.length, 1);
  assert.match(logs[0], /wrong-layout search is off/);
});

const hasXkb = (() => {
  try { execFileSync('xkbcli', ['--help'], { stdio: 'ignore' }); return fs.existsSync(KEYSYMS_FILE); } catch { return false; }
})();

test('the OS\'s own data: us and ru as xkeyboard-config describes them', { skip: !hasXkb && 'no XKB on this machine (the gateway image has it)' }, () => {
  const swap = keyboardSwap(['us', 'ru'], { compile: compileKeymap });
  assert.deepEqual(swap('ghbdtn'), ['привет']);
  assert.deepEqual(swap('руддщ'), ['hello']);
  assert.deepEqual(swap('[jhjij'), ['хорошо']);
  assert.deepEqual(swap('`krf'), ['ёлка']);
});
