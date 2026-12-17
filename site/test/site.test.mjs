// SPDX-License-Identifier: AGPL-3.0-only
// The landing page builds into site/dist (index.html and the screenshots it shows). Its first screen
// has one button; the chooser leads to three paths that work without a script, each ending in the same
// "get the app" step; it loads nothing from anywhere else and carries no personal data. Its look is
// held to suslik/assets/look.css by setup/test/look.test.mjs.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { execFileSync } from 'node:child_process';
import { test } from 'node:test';
import { JS, SETUP_URL, build, usedImages } from '../build.mjs';

const page = build();
// The lens (an SVG filter whose maps are data: images) is checked on its own; the rest of the page without it.
const LENS = /<svg class="lens"[\s\S]*?<\/svg>/.exec(page)?.[0] ?? '';
const body = page.replace(/<style>[\s\S]*?<\/style>/, '').replace(LENS, '');
const section = (id) => { const m = new RegExp(`<section[^>]*(?:id|aria-labelledby)="${id}"[\\s\\S]*?</section>`).exec(body); assert.ok(m, id); return m[0]; };
const count = (s, needle) => s.split(needle).length - 1;

test('the command line writes index.html and every image it uses', () => {
  const out = mkdtempSync(join(tmpdir(), 'site-'));
  try {
    execFileSync(process.execPath, [join(import.meta.dirname, '../build.mjs'), '--out', out]);
    assert.equal(readFileSync(join(out, 'index.html'), 'utf8'), page);
    for (const [, src] of page.matchAll(/(?:src|srcset)="((?!data:)[^"]*)"/g)) {
      for (const part of src.split(',')) {
        const file = part.trim().split(' ')[0];
        assert.ok(existsSync(join(out, file)), file);
      }
    }
    for (const f of ['aurora.js', 'motion.js', 'arch.js', ...['index', 'gl', 'cpu', 'shaders', 'store', 'curtains'].map((f) => `coaurora/${f}.js`)]) assert.ok(existsSync(join(out, JS, f)), f);
    // a browser may hold last week's scripts with today's page, so the scripts' address changes when any of them does
    assert.deepEqual(readdirSync(join(out, 'js')), [JS.slice(3)]);
    const hash = createHash('sha256');
    for (const f of readdirSync(join(out, JS), { recursive: true }).filter((n) => n.endsWith('.js')).sort()) hash.update(`${f}\0`).update(readFileSync(join(out, JS, f)));
    assert.equal(JS, `js/${hash.digest('hex').slice(0, 12)}`);
    const shipped = readdirSync(join(out, 'img'));
    assert.deepEqual(shipped.sort(), usedImages(page), 'only the images the page uses');
    assert.deepEqual(readdirSync(join(import.meta.dirname, '../img')).sort(), usedImages(page), 'site/img holds no image the page does not use');
    const total = shipped.reduce((n, f) => n + statSync(join(out, 'img', f)).size, 0);
    assert.ok(total < 4_000_000, `images ${total} bytes`);
    for (const f of shipped) assert.ok(statSync(join(out, 'img', f)).size < 220_000, f);
    // the first screen loads fast: its two pictures at 2x, in the format a browser takes first (one scheme)
    const showcase = /<figure class="showcase"[\s\S]*?<\/figure>/.exec(page)[0];
    const first = [...showcase.matchAll(/img\/([^ ]+\.avif) 2x/g)].map((m) => m[1]);
    const firstBytes = first.reduce((n, f) => n + statSync(join(out, 'img', f)).size, 0);
    assert.ok(first.length === 2 && firstBytes < 450_000, `first screen ${first} ${firstBytes} bytes`);
  } finally { rmSync(out, { recursive: true, force: true }); }
});

test('without the script, or with reduced motion, nothing is hidden: motion styles need html.motion', () => {
  const css = readFileSync(join(import.meta.dirname, '../style.css'), 'utf8');
  for (const m of css.matchAll(/^([^{}@/][^{]*)\{[^}]*opacity:\s*0[;\s]/gm)) assert.match(m[1], /html\.motion/, m[1]);
  const js = readFileSync(join(import.meta.dirname, '../motion.js'), 'utf8');
  assert.match(js, /if \(!matchMedia\('\(prefers-reduced-motion: reduce\)'\)\.matches\) \{\n  root\.classList\.add\('motion'\);/);
});

test('one setup time everywhere: about 10 minutes', () => {
  const times = [...body.matchAll(/(?:about|About) (\d+) minutes/g)].map((m) => m[1]);
  assert.ok(times.length >= 5);
  assert.deepEqual([...new Set(times)], ['10']);
});

test('the page wears the look, light, as liquid glass', () => {
  assert.ok(page.includes(readFileSync(join(import.meta.dirname, '../../suslik/assets/look.css'), 'utf8')));
  assert.match(page, /<html lang="en" class="light liquid">/);
  assert.doesNotMatch(page, /prefers-color-scheme: light/, "one look: light");
  assert.doesNotMatch(page, /\{\{/);
});

test('the first screen has one button, "Start using", to the chooser', () => {
  const hero = /<header class="hero"[\s\S]*?<\/header>/.exec(body)[0];
  assert.deepEqual([...hero.matchAll(/<a class="button[^"]*" href="([^"]*)">([^<]*)</g)].map((m) => [m[1], m[2]]), [['#start', 'Start using']]);
  assert.equal(count(hero, '<a '), 1, 'nothing else to click there');
});

test('the chooser offers three paths; each needs no script, says what it needs, and ends with the apps', () => {
  const chooser = section('start');
  assert.deepEqual([...chooser.matchAll(/class="option" href="#(\w+)"/g)].map((m) => m[1]), ['cloud', 'linux', 'mac']);
  assert.match(chooser, /Recommended/);
  assert.match(page, /\.path:not\(:target\) \{ display: none; \}/);
  for (const id of ['cloud', 'linux', 'mac']) {
    const s = section(id);
    assert.match(s, /class="card path"/);
    assert.match(s, /href="#start">Other choices</);
    // what you need comes first, the AI among it; the key's click path is the setup page's (its step 1)
    assert.match(s, /<div class="needs"><h3>You'll need<\/h3>[\s\S]*a Claude Pro or Max subscription, or a paid API key from Anthropic or OpenAI/);
    assert.match(s, /<li class="final"><h3>Get the app and scan the code<\/h3>[\s\S]*<\/ol>/);
    assert.ok(s.includes('href="https://testflight.apple.com/join/ABY4YEQX"'), `${id}: iPhone`);
    assert.ok(s.includes('href="https://github.com/jagajaga/suslik-android/releases/latest/download/suslik.apk"'), `${id}: Android`);
    assert.ok(s.includes('href="https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.dmg">Mac</a><span>macOS 26 or later</span>'), `${id}: Mac`);
  }
  assert.match(section('linux'), /public IP address, with ports 80 and 443/);
  assert.match(section('mac'), /Run Suslik on This Mac/);
  // The Mac's download is the disk image (drag to Applications), never the zip Sparkle updates from.
  assert.doesNotMatch(page, /Suslik\.zip/);
  assert.match(section('mac'), /href="https:\/\/github\.com\/jagajaga\/suslik-mac\/releases\/latest\/download\/Suslik\.dmg">Download for Mac</);
  // the cloud and Linux paths: one way on (to the setup page), then an overview of its steps, in its order
  for (const id of ['cloud', 'linux']) {
    const s = section(id);
    assert.deepEqual([...s.matchAll(/<a class="button start-setup" href="([^"]+)">([^<]+)</g)].map((m) => m[2]), ['Start the setup'], id);
    assert.ok(s.indexOf('start-setup') < s.indexOf('<ol class="steps">'), `${id}: the button before the overview`);
    const steps = [...s.matchAll(/<li(?: class="final")?><h3>([^<]+)</g)].map((m) => m[1]);
    assert.deepEqual(steps, ['Your AI', 'About you', id === 'cloud' ? 'Your server' : 'Run one command', 'Install', 'Get the app and scan the code'], id);
  }
  assert.match(chooser, /never need a domain/);
});

test('"Start the setup" leads to the official setup page, or the one --setup-url names', () => {
  // The release's setup.sh lets only that page's origin follow an install (release-draft.yml).
  assert.equal(SETUP_URL, 'https://jagajaga.me/suslik/setup');
  const links = (p) => [...p.matchAll(/<a class="button start-setup" href="([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(links(page), [SETUP_URL, SETUP_URL]);
  assert.ok(!page.includes('github.io'), 'no GitHub Pages address: it redirects back to this site');
  assert.deepEqual(links(build({ setupUrl: 'https://setup.example.org/start' })), Array(2).fill('https://setup.example.org/start'));
  for (const bad of ['http://setup.example.org/', 'javascript:alert(1)', 'https://x.example/"><script>']) assert.throws(() => build({ setupUrl: bad }), /--setup-url/);
  const out = mkdtempSync(join(tmpdir(), 'site-'));
  try {
    execFileSync(process.execPath, [join(import.meta.dirname, '../build.mjs'), '--out', out, '--setup-url', 'https://setup.example.org/start']);
    assert.deepEqual(links(readFileSync(join(out, 'index.html'), 'utf8')), Array(2).fill('https://setup.example.org/start'));
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
});

test('every screenshot has alt text and its size; those below the first screen load lazily', () => {
  const all = [...body.matchAll(/<img [^>]*>/g)].map((m) => m[0]);
  // the picture above the first card is decoration (the h1 says Suslik), as on the setup page
  assert.match(all[0], /^<img class="mascot" src="data:image\/webp;base64,[^"]+" alt="" aria-hidden="true"/);
  const imgs = all.slice(1);
  assert.ok(imgs.length >= 6 + 9);
  for (const img of imgs) {
    assert.match(img, / alt="[^"]+"/, img);
    assert.match(img, / width="\d+" height="\d+"/, img);
  }
  // the two in the showcase load first; every other one when it scrolls near
  const showcase = /<figure class="showcase"[\s\S]*?<\/figure>/.exec(body)[0];
  for (const img of imgs) {
    if (showcase.includes(img)) assert.match(img, /fetchpriority="high"/, img);
    else assert.match(img, /loading="lazy"/, img);
  }
});

test('it loads nothing from elsewhere: three scripts of its own (the aurora, the motion, the architecture panel), no stylesheet, no remote image; a CSP that says so', () => {
  assert.deepEqual([...page.matchAll(/<script[^>]*>/g)].map((m) => m[0]), [`<script type="module" src="${JS}/aurora.js">`, `<script type="module" src="${JS}/motion.js">`, `<script type="module" src="${JS}/arch.js">`]);
  for (const f of ['motion.js', 'arch.js']) assert.doesNotMatch(readFileSync(join(import.meta.dirname, '..', f), 'utf8'), /\bimport\b|fetch\(|XMLHttpRequest/, f);
  assert.doesNotMatch(page, /<link |<iframe|@import/i);
  const aurora = readFileSync(join(import.meta.dirname, '../aurora.js'), 'utf8');
  assert.deepEqual([...aurora.matchAll(/from '([^']+)'/g)].map((m) => m[1]), ['./coaurora/index.js']);
  assert.doesNotMatch(page, /\b(?:src|srcset)="(?!img\/|data:|js\/[0-9a-f]{12}\/(?:aurora|motion|arch)\.js")/);
  assert.doesNotMatch(page.replace(LENS, ''), /url\((?!data:|#liquid-lens\)|#ax-h-(?:pub|in|out)\))/);
  for (const [, href] of LENS.matchAll(/href="([^"]*)"/g)) assert.match(href, /^data:image\/svg\+xml,/);
  assert.ok(LENS.includes('<filter id="liquid-lens"'));
  assert.match(page, /Content-Security-Policy" content="default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self' data:/);
});

test('every link is https or an anchor on the page', () => {
  for (const [, href] of body.matchAll(/href="([^"]*)"/g)) {
    if (href.startsWith('#')) assert.match(body, new RegExp(`id="${href.slice(1)}"`), href);
    else assert.match(href, /^https:\/\//, href);
  }
});

test('the story is five pillars, in order, each with a picture or examples', () => {
  const kickers = [...body.matchAll(/<p class="kicker">\d · ([^<]+)<\/p>/g)].map((m) => m[1]);
  assert.deepEqual(kickers, ['Integration', 'Interconnection', 'Memory', 'Complicated requests', 'Full automation']);
  for (const n of [1, 2, 3, 4, 5]) {
    const s = section(`p${n}-h`.replace(/-h$/, '') + '-h');
    assert.match(s, /<h2 id="p\d-h" class="band-title">[^<]+<\/h2>\s*<p class="band-lede">[^<]+<\/p>/);
    assert.ok(/<picture class="shot">|<figure class="hub"|class="card ask/.test(s), `pillar ${n} shows something`);
  }
  assert.match(section('p1-h'), /<figure class="hub" aria-label="[^"]{40,}">/);
  assert.ok(body.indexOf('id="p1-h"') < body.indexOf('id="why-h"'), 'the pillars come before the comparison');
});

test('the examples ask one question and answer it from several sources, named', () => {
  const asks = [...body.matchAll(/<li class="card ask[^"]*">([\s\S]*?<\/p>)<\/li>/g)].map((m) => m[1]);
  assert.ok(asks.length >= 6 && asks.length <= 10, `${asks.length} examples`);
  for (const a of asks) {
    assert.match(a, /<p class="q">[\s\S]+?<\/p>\s*(?:<ol class="steps-row"[\s\S]*?<\/ol>\s*)?<p class="a">[^<]+/);
    assert.ok(count(a.replace(/<span class="sr">[^<]*<\/span>/, ''), '<span>') >= 1, a);
  }
  assert.ok(asks.filter((a) => count(a, '<span>') >= 2).length >= asks.length - 1, 'most combine sources');
  assert.ok(body.indexOf('class="card ask') < body.indexOf('id="why-h"'), 'early: in the pillars, before the comparison');
});

test('the comparison is with personal agents, row by row, and fair about where they are easier', () => {
  const table = /<table class="compare">[\s\S]*?<\/table>/.exec(body)[0];
  const products = [...table.matchAll(/<th scope="col"[^>]*>([^<]+)<\/th>/g)].map((m) => m[1]);
  assert.deepEqual(products, ['Suslik', 'Muse (Meta)', 'Instinct', 'Poke', 'OpenClaw']);
  const rows = [...table.matchAll(/<tr><th scope="row">([^<]+)<\/th>([\s\S]*?)<\/tr>/g)];
  assert.ok(rows.length >= 9, `${rows.length} rows`);
  for (const [, , cells] of rows) {
    assert.deepEqual([...cells.matchAll(/data-label="([^"]+)"/g)].map((m) => m[1]), products, 'every cell names its product');
  }
  assert.ok(count(table, '<span class="tag">Easier</span>') >= 1);
  assert.match(body, /The others are easier to start: there is no server/);
});

test('a Claude subscription is an equal way: the page never says it is not enough', () => {
  assert.doesNotMatch(body, /not enough|no key for it/i);
  // memory runs on the subscription too (graphiti_memgraph/subscription.py): never an OpenAI key "for memory" on it
  assert.doesNotMatch(body, /subscription[^<]*(also )?(takes|needs) an OpenAI/i);
  assert.match(body, /memory of facts still needs a key or a Claude subscription/);
  assert.match(section('start'), /paid API key from Anthropic or OpenAI, or a Claude Pro\/Max subscription/);
});

test('no personal data: no e-mail address, phone number or server address', () => {
  const text = body.replace(/(?:src|srcset|style)="[^"]*"/g, '').replace(/<svg[\s\S]*?<\/svg>/g, '');
  assert.doesNotMatch(text, /[\w.+-]+@[\w-]+\.[\w.]+/);
  assert.doesNotMatch(text, /\+?\d[\d ()-]{8,}\d/);
  assert.doesNotMatch(text, /\b\d{1,3}(\.\d{1,3}){3}\b|suslik\.example\.net/);
});

// Every claim true of what ships. Backups are turned on with a command on the server until the setup does it;
// the WhatsApp import reads an Android phone's Google Drive backup; Gmail and Calendar need the user's own
// Google OAuth client (docs/modules/whatsapp.md, docs/modules/google.md). A first-time user took "No terminal"
// and "your full WhatsApp history" at their word.
test('the page promises nothing that is not true yet: backups, WhatsApp, Gmail, the Linux terminal', () => {
  assert.doesNotMatch(body, /no terminal/i);
  assert.match(body, /Backups that restore<\/strong><span>[^<]*Turn them on in the app: Settings ▸ Backups/);  // backup.destination switches the module on (suslik/docs/API.md)
  assert.doesNotMatch(body, /Telegram and WhatsApp history/);
  for (const where of [/All of them[^<]*WhatsApp's from an Android phone's Google Drive backup/, /WhatsApp import needs an Android phone that backs up to Google Drive/]) assert.match(body, where);
  assert.match(body, /Gmail needs a Google sign-in setup of your own/);
  assert.match(section('start'), /run one command in its terminal/);
});

// How it works: the server's architecture (site/arch.mjs), drawn as markup: one SVG for wide screens, the same boxes as
// layers for narrow ones, every part a button that opens one shared panel (site/arch.js). Every box is a service of
// stack/compose.yml or a store it keeps.
test('"How it works" draws the real services, and every part opens the one details panel', async () => {
  const { BOXES, EDGES, DETAILS } = await import('../arch.mjs');
  const s = section('arch-h');
  assert.doesNotMatch(s, /<img |<picture/, 'drawn, not a picture');
  const compose = readFileSync(join(import.meta.dirname, '../../stack/compose.yml'), 'utf8');
  for (const b of BOXES.filter((x) => x.kind === 'svc' || x.kind === 'core')) {
    for (const name of b.name.split(' · ').filter((n) => /^[a-z][a-z-]+$/.test(n) && !['importers', 'feeders', 'updates', 'backup', 'couchdb', 'bridge'].includes(n))) {
      if (b.id === 'cx-run') continue;
      assert.match(compose, new RegExp(`^  ${name}:`, 'm'), `${name} is a service of stack/compose.yml`);
    }
  }
  for (const n of ['couchdb', 'bridge', 'backup']) assert.match(compose, new RegExp(`^  ${n}:`, 'm'), n);
  const ids = new Set(BOXES.map((b) => b.id));
  for (const e of EDGES) assert.ok(ids.has(e.from) && ids.has(e.to), `${e.from} -> ${e.to}`);
  for (const b of BOXES) assert.ok(DETAILS[b.id]?.what, `${b.id} has details`);
  // every box and line is a button with its details; the narrow layers' rows too; one panel for all of them
  const hits = [...s.matchAll(/class="ax-hit" data-ax="([^"]+)"[^>]*tabindex="0" role="button"/g)].map((m) => m[1]);
  assert.equal(hits.length, BOXES.length + EDGES.length);
  for (const id of hits) assert.match(s, new RegExp(`<div data-ax="${id}"><p class="ax-p-kind">`), id);
  assert.equal(count(s, '<button type="button" class="ax-row'), BOXES.length);
  assert.equal(count(page, 'class="card glass frost ax-panel" role="dialog"'), 1);
  // the trust boundary and the approvals are on the drawing
  assert.match(s, /ax-zone-srv/); assert.match(s, /ax-zone-out/);
  for (const g of ['your authenticator code', 'send: your tap', 'add-on: your signed OK']) assert.ok(s.includes(g), g);
  assert.doesNotMatch(s, /\b\d{1,3}(\.\d{1,3}){3}\b|sslip|nip\.io|:\d{2,5}\b/, 'no address or port of a real server');
  assert.ok(body.indexOf('id="arch-h"') > body.indexOf('id="p5-h"') && body.indexOf('id="arch-h"') < body.indexOf('id="why-h"'), 'after the pillars, before the comparison');
});

test('the panel script: keyboard, Esc, and focus back', () => {
  const js = readFileSync(join(import.meta.dirname, '../arch.js'), 'utf8');
  for (const k of ["'Enter'", "' '", "'Escape'", 'opener.focus', 'title.focus']) assert.ok(js.includes(k), k);
});

test('the details panel is opaque, keeps the lit parts in view, and the old captions styles are gone', () => {
  const css = readFileSync(join(import.meta.dirname, '../style.css'), 'utf8');
  const js = readFileSync(join(import.meta.dirname, '../arch.js'), 'utf8');
  // a frosted card is see-through, and a colour in any but the last background layer voids the whole rule
  const rule = css.match(/html\.liquid \.arch \.ax-panel\.glass\.frost \{[^}]*\}/)?.[0] ?? '';
  assert.match(rule, /background: [^;]*, var\(--backdrop\);/, 'the panel ends on the opaque backdrop');
  assert.doesNotMatch(rule.replace(/linear-gradient\([^)]*\)/g, ''), /var\(--glass-solid\),/, 'no colour before the last layer');
  assert.ok(js.includes('panel.dataset.side') && js.includes("querySelector('.nav')"), 'wide: picks a side; narrow: clears the nav');
  assert.doesNotMatch(css, /\.ideas\b/);
});
