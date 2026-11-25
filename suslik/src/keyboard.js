// SPDX-License-Identifier: AGPL-3.0-only

// A word typed with the wrong keyboard layout on (a Russian word typed on the US keys), read as meant: key positions taken from
// the operating system's own keyboard data, never from a table of ours. XKB is that data on Linux: xkeyboard-config
// describes every layout, `xkbcli compile-keymap` resolves one into the symbols each physical key types per layout
// (group) and shift level, and the X11 keysym registry (xorgproto's keysymdef.h) gives each symbol's character. The
// layouts are the install's (SUSLIK_KEYBOARD_LAYOUTS, XKB names such as "us,ru"); none set, nothing is swapped.

import { execFileSync } from 'node:child_process';
import fs from 'node:fs';

export const KEYSYMS_FILE = '/usr/include/X11/keysymdef.h';

/** keysymdef.h → Map(keysym name → character), from each definition's "U+XXXX" note. */
export function parseKeysyms (text) {
  const out = new Map();
  for (const m of String(text).matchAll(/^#define XK_(\w+)\s+0x[0-9a-fA-F]+\s*\/\*\s*\(?U\+([0-9A-Fa-f]{4,6})\b/gm)) {
    if (!out.has(m[1])) out.set(m[1], String.fromCodePoint(parseInt(m[2], 16)));
  }
  return out;
}

/** A keysym's character: by name, or XKB's own Unicode forms ("U0439", "0x1000439"); '' when it types none. */
export function keysymChar (sym, keysyms) {
  if (keysyms.has(sym)) return keysyms.get(sym);
  let m = /^U([0-9A-Fa-f]{4,6})$/.exec(sym);
  if (m) return String.fromCodePoint(parseInt(m[1], 16));
  m = /^0x0*1([0-9A-Fa-f]{6})$/.exec(sym);
  if (m) return String.fromCodePoint(parseInt(m[1], 16));
  return '';
}

/**
 * `xkbcli compile-keymap` output → Map(key name → groups, each the list of keysyms by shift level), groups in the order
 * of the layouts asked for.
 */
export function parseKeymap (text) {
  const keys = new Map();
  for (const k of String(text).matchAll(/\bkey\s+<([^>]+)>\s*\{([\s\S]*?)\};/g)) {
    const groups = [];
    for (const g of k[2].matchAll(/symbols\[(\d+)\]\s*=\s*\[([^\]]*)\]/g)) {
      groups[Number(g[1]) - 1] = g[2].split(',').map((s) => s.trim());
    }
    if (groups.length) keys.set(k[1], groups);
  }
  return keys;
}

/**
 * Per layout: the key and level that type each character (the lowest level wins) and the character at each key and level.
 * keymap: parseKeymap's result; n: the number of layouts.
 */
export function layoutMaps (keymap, keysyms, n) {
  const maps = Array.from({ length: n }, () => ({ pos: new Map(), char: new Map() }));
  for (const [key, groups] of keymap) {
    for (let g = 0; g < n; g++) {
      (groups[g] || []).forEach((sym, level) => {
        const c = keysymChar(sym, keysyms);
        if (!c || [...c].length !== 1) return;
        const at = `${key}/${level}`;
        maps[g].char.set(at, c);
        const was = maps[g].pos.get(c);
        if (!was || Number(was.split('/')[1]) > level) maps[g].pos.set(c, at);
      });
    }
  }
  return maps;
}

/** The readings of `word` typed on each other layout's keys: lower case, each different from the word. */
export function swapWith (maps, word) {
  const s = String(word).toLowerCase();
  const chars = [...s];
  const out = [];
  if (!chars.length) return out;
  maps.forEach((from, a) => {
    const at = chars.map((c) => from.pos.get(c));
    if (at.some((p) => !p)) return;
    maps.forEach((to, b) => {
      if (a === b) return;
      const mapped = at.map((p) => to.char.get(p));
      if (mapped.some((c) => !c)) return;
      const w = mapped.join('').toLowerCase();
      if (w !== s && !out.includes(w)) out.push(w);
    });
  });
  return out;
}

/**
 * The swap for the given XKB layouts: word → its readings on the other layouts ([] when none). Built on first use;
 * no layouts, or no XKB on this machine, and it swaps nothing (logged once).
 */
export function keyboardSwap (layouts, { compile = compileKeymap, keysymsText = () => fs.readFileSync(KEYSYMS_FILE, 'utf8'), log = () => {} } = {}) {
  const names = (layouts || []).map((s) => String(s).trim()).filter(Boolean);
  let maps = null;
  return (word) => {
    if (names.length < 2) return [];
    if (!maps) {
      try {
        maps = layoutMaps(parseKeymap(compile(names)), parseKeysyms(keysymsText()), names.length);
      } catch (e) {
        log(`keyboard layouts ${names.join(',')} unavailable (${e.message}); wrong-layout search is off`);
        maps = [];
      }
    }
    return maps.length ? swapWith(maps, word) : [];
  };
}

/** The keymap of these layouts, one per group, as xkbcommon compiles it from xkeyboard-config. */
export function compileKeymap (names) {
  return execFileSync('xkbcli', ['compile-keymap', '--layout', names.join(',')], { encoding: 'utf8', timeout: 10_000, stdio: ['ignore', 'pipe', 'ignore'] });
}
