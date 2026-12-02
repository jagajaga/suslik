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
// are one look (look.css turns the dark aurora light for both).
test('the setup page and the landing page draw the same aurora', () => {
  const opts = (src) => {
    const m = /aurora\(document\.body, \{([\s\S]*?)\}\);/.exec(src);
    assert.ok(m, 'an aurora(document.body, {...}) call');
    return m[1].split('\n').map((l) => l.replace(/\/\/.*$/, '').trim()).filter(Boolean).map((l) => l.replace(/,$/, '')).sort();
  };
  assert.deepEqual(opts(readFileSync(join(repo, 'setup/src/main.js'), 'utf8')), opts(readFileSync(join(repo, 'site/aurora.js'), 'utf8')));
  assert.match(readFileSync(join(repo, 'setup/index.html'), 'utf8'), /<html lang="en" class="light liquid">/);
});
