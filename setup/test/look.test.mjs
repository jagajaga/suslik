// SPDX-License-Identifier: AGPL-3.0-only
// THE look: the setup page and the server's pairing landing page wear one stylesheet,
// suslik/assets/look.css (colours, type, the background, THE card, THE button). Each page adds only
// its own layout, and that layout may not write a colour, a token or a card or button of its own:
// two pages restyled one at a time drift apart (the pairing page was beige with dark green buttons).
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { test } from 'node:test';

const repo = join(import.meta.dirname, '../..');
const LOOK = readFileSync(join(repo, 'suslik/assets/look.css'), 'utf8');

// Comments, and masks: a mask's stops are opacities (#000 is "shown"), never a colour anyone sees.
const stripComments = (css) => css.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(?:-webkit-)?mask-image\s*:[^;}]*/g, '');

// The knobs a component of the look offers (custom properties look.css sets on a rule other than
// :root, such as the mascot's --fade-from): a page may turn those. Tokens (on :root) it may not.
const KNOBS = new Set([...stripComments(LOOK).replace(/:root[^{]*\{[^}]*\}/g, '').matchAll(/(?:^|[\s;{])(--[\w-]+)\s*:/g)].map((m) => m[1]));

/** What a page's own CSS writes that only look.css may: a list of problems, empty when it keeps to the look. */
export function ownLook(css) {
  const text = stripComments(css).replace(/(?:^|[\s;{])(--[\w-]+)\s*:/g, (all, name) => (KNOBS.has(name) ? all.replace(name, 'knob') : all));
  const rules = [
    [/#[0-9a-f]{3,8}\b/i, 'a hex colour'],
    [/\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color|color-mix|light-dark)\(/i, 'a colour function'],
    [/(?:^|[\s;{])(?:white|black|gr[ae]y|silver|beige|ivory|wheat|red|green|blue|navy|teal|olive)\s*[;})!]/im, 'a named colour'],
    [/(?:^|[\s;{])--[\w-]+\s*:/, 'a custom property of its own'],
    [/(?:^|[},])\s*\.(?:card|button)(?:\.[\w-]+)*(?::[\w-]+)?\s*[{,]/, 'its own card or button rule'],
    [/backdrop-filter|box-shadow|text-shadow|filter\s*:/i, 'an effect of its own'],
  ];
  return rules.filter(([re]) => re.test(text)).map(([re, what]) => `${what}: ${text.match(re)[0].trim()}`);
}

// The pairing page's own layout: the LAYOUT template in suslik/src/pair-page.js (read as text: the
// server's modules need its packages, which the setup page's tests do not install).
function pairLayout() {
  const src = readFileSync(join(repo, 'suslik/src/pair-page.js'), 'utf8');
  const m = /^const LAYOUT = `([^`]*)`;$/m.exec(src);
  assert.ok(m, 'suslik/src/pair-page.js has its layout in `const LAYOUT = `...`;`');
  assert.match(src, /^const STYLE = LOOK \+ LAYOUT\.trim\(\);$/m, 'the pairing page wears look.css, then its layout, nothing else');
  assert.match(src, /readFileSync\(new URL\('\.\.\/assets\/look\.css', import\.meta\.url\), 'utf8'\)/);
  return m[1];
}

test('look.css holds the colours, the background and THE card and button', () => {
  for (const s of ['--backdrop:', '--accent:', '--aurora-still:', '--grain:', 'html {', '.card {', '.button {', '.button.quiet {', 'body > canvas {']) {
    assert.ok(LOOK.includes(s), s);
  }
  assert.ok(ownLook(LOOK).length > 0, 'the guard finds what look.css writes');
});

test("no page's own CSS writes a colour, a token, or a card or button of its own", () => {
  assert.deepEqual(ownLook(readFileSync(join(repo, 'setup/style.css'), 'utf8')), [], 'setup/style.css');
  assert.deepEqual(ownLook(pairLayout()), [], 'the pairing page (suslik/src/pair-page.js LAYOUT)');
  assert.deepEqual(ownLook(readFileSync(join(repo, 'site/style.css'), 'utf8')), [], 'the landing page (site/style.css)');
});

test('the guard catches each way of drifting', () => {
  for (const bad of [
    'body { background: #f6f5f1; }', 'a { color: rgb(31 95 74); }', 'p { color: white; }', ':root { --btn: x; }',
    '.button { padding: 0; }', 'main, .card { gap: 0; }', '.button.quiet:hover { opacity: 1; }', 'main { box-shadow: 0 0 1px; }',
  ]) assert.notDeepEqual(ownLook(bad), [], bad);
  assert.deepEqual([...KNOBS].sort(), ['--fade', '--fade-from', '--mx', '--my', '--rim']);
  assert.notDeepEqual(ownLook(':root { --accent: x; }'), [], 'a token is not a knob');
  for (const ok of ['.mascot { --fade-from: 76%; }', 'main .button { align-self: stretch; }', '.more { border-top: 1px solid var(--card-edge); }', '/* #fff, rgb(0 0 0) */ p { margin: 0; }', 'pre { mask-image: linear-gradient(transparent, #000 2rem); }']) {
    assert.deepEqual(ownLook(ok), [], ok);
  }
});

// The setup page draws the landing page's aurora: the same coaurora options, so the two light pages
// are one look (coaurora turns it light for both, on <html class="light">).
test('the setup page and the landing page draw the same aurora', () => {
  const opts = (src) => {
    const m = /aurora\(document\.body, \{([\s\S]*?)\}\);/.exec(src);
    assert.ok(m, 'an aurora(document.body, {...}) call');
    return m[1].split('\n').map((l) => l.replace(/\/\/.*$/, '').trim()).filter(Boolean).map((l) => l.replace(/,$/, '')).sort();
  };
  assert.deepEqual(opts(readFileSync(join(repo, 'setup/src/main.js'), 'utf8')), opts(readFileSync(join(repo, 'site/aurora.js'), 'utf8')));
  assert.match(readFileSync(join(repo, 'setup/index.html'), 'utf8'), /<html lang="en" class="light liquid">/);
});

// The grain tile repeats every 64 px over the whole page, so a row or column of it that is darker on average draws a
// faint line every 64 px. Its 64 noise samples per column had drawn some 20 grey levels apart (at alpha 5: 0.4 of a
// level on screen, a grid the background's edge check measured at up to 4.07 against its limit of 4, setup / browsers
// 2026-12-05). Every row and column now has the same mean.
test('the grain tile has the same mean grey in every row and column, so its repeats draw no grid', async () => {
  const { inflateSync } = await import('node:zlib');
  const png = Buffer.from(/--grain: url\(data:image\/png;base64,([A-Za-z0-9+/=]+)\)/.exec(LOOK)[1], 'base64');
  const w = png.readUInt32BE(16), h = png.readUInt32BE(20);
  assert.deepEqual([w, h, png[24], png[25]], [64, 64, 8, 4], '64x64, 8-bit grey and alpha');
  let idat = Buffer.alloc(0);
  for (let p = 8; p < png.length;) {
    const n = png.readUInt32BE(p), type = png.toString('latin1', p + 4, p + 8);
    if (type === 'IDAT') idat = Buffer.concat([idat, png.subarray(p + 8, p + 8 + n)]);
    p += 12 + n;
  }
  const raw = inflateSync(idat), stride = w * 2, grey = [];
  let prev = new Uint8Array(stride);
  for (let y = 0, i = 0; y < h; y++, i += stride + 1) {
    const f = raw[i], line = Uint8Array.from(raw.subarray(i + 1, i + 1 + stride));
    for (let x = 0; x < stride; x++) {
      const a = x >= 2 ? line[x - 2] : 0, b = prev[x], c = x >= 2 ? prev[x - 2] : 0;
      const pr = a + b - c, pa = Math.abs(pr - a), pb = Math.abs(pr - b), pc = Math.abs(pr - c);
      line[x] = (line[x] + [0, a, b, (a + b) >> 1, pa <= pb && pa <= pc ? a : pb <= pc ? b : c][f]) & 255;
    }
    grey.push(Array.from({ length: w }, (_, x) => line[x * 2]));
    prev = line;
  }
  const cols = Array.from({ length: w }, (_, x) => grey.reduce((s, r) => s + r[x], 0) / h);
  const rows = grey.map((r) => r.reduce((s, v) => s + v, 0) / w);
  const spread = (m) => Math.max(...m) - Math.min(...m);
  assert.ok(spread(cols) <= 1, `column means differ by ${spread(cols).toFixed(1)} grey levels`);
  assert.ok(spread(rows) <= 1, `row means differ by ${spread(rows).toFixed(1)} grey levels`);
});
