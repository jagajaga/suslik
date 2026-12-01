// SPDX-License-Identifier: AGPL-3.0-only
// The landing page builds into site/dist (index.html and the screenshots it shows). Its first screen
// has one button; the chooser leads to three paths that work without a script, each ending in the same
// "get the app" step; it loads nothing from anywhere else and carries no personal data. Its look is
// held to suslik/assets/look.css by setup/test/look.test.mjs.
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { execFileSync } from 'node:child_process';
import { test } from 'node:test';
import { build, usedImages } from '../build.mjs';

const page = build();
const body = page.replace(/<style>[\s\S]*?<\/style>/, '');
const section = (id) => { const m = new RegExp(`<section[^>]*id="${id}"[\\s\\S]*?</section>`).exec(body); assert.ok(m, id); return m[0]; };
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
    const shipped = readdirSync(join(out, 'img'));
    assert.deepEqual(shipped.sort(), usedImages(page), 'only the images the page uses');
    assert.deepEqual(readdirSync(join(import.meta.dirname, '../img')).sort(), usedImages(page), 'site/img holds no image the page does not use');
    const total = shipped.reduce((n, f) => n + statSync(join(out, 'img', f)).size, 0);
    assert.ok(total < 700_000, `images ${total} bytes`);
    for (const f of shipped.filter((f) => f.endsWith('.webp'))) assert.ok(statSync(join(out, 'img', f)).size < 60_000, f);
  } finally { rmSync(out, { recursive: true, force: true }); }
});

test('the page wears the look and offers light and dark', () => {
  assert.ok(page.includes(readFileSync(join(import.meta.dirname, '../../suslik/assets/look.css'), 'utf8')));
  assert.match(page, /<html lang="en" class="schemes">/);
  assert.doesNotMatch(page, /\{\{/);
});

test('the first screen has one button, "Start using", to the chooser', () => {
  const hero = /<section class="card hero"[\s\S]*?<\/section>/.exec(body)[0];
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
    assert.match(s, /Get a paid API key, or use your Claude subscription[\s\S]*console\.anthropic\.com[\s\S]*platform\.openai\.com/);
    assert.match(s, /A paid API key from Anthropic or OpenAI, or a Claude Pro\/Max subscription/);
    assert.match(s, /<li class="final"><h3>Get the app and scan the code<\/h3>[\s\S]*<\/ol>/);
    assert.ok(s.includes('href="https://testflight.apple.com/join/ABY4YEQX"'), `${id}: iPhone`);
    assert.ok(s.includes('href="https://github.com/jagajaga/suslik-android/releases/latest/download/suslik.apk"'), `${id}: Android`);
    assert.ok(s.includes('href="https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.zip"'), `${id}: Mac`);
  }
  assert.match(section('linux'), /public IP address, with ports 80 and 443/);
  assert.match(section('mac'), /Run Suslik on This Mac/);
  assert.match(chooser, /never need a domain/);
});

test('every screenshot has alt text and its size; those below the first screen load lazily', () => {
  const all = [...body.matchAll(/<img [^>]*>/g)].map((m) => m[0]);
  // the picture above the first card is decoration (the h1 says Suslik), as on the setup page
  assert.match(all[0], /^<img class="mascot" src="data:image\/webp;base64,[^"]+" alt="" aria-hidden="true"/);
  const imgs = all.slice(1);
  assert.ok(imgs.length >= 4 + 9);
  for (const img of imgs) {
    assert.match(img, / alt="[^"]+"/, img);
    assert.match(img, / width="\d+" height="\d+"/, img);
  }
  for (const img of imgs.slice(4)) assert.match(img, /loading="lazy"/, img);
});

test('it loads nothing from elsewhere: no script, no stylesheet, no remote image; a CSP that says so', () => {
  assert.doesNotMatch(page, /<script|<link |<iframe|@import/i);
  assert.doesNotMatch(page, /\b(?:src|srcset)="(?!img\/|data:)/);
  assert.doesNotMatch(page, /url\((?!data:)/);
  assert.match(page, /Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:/);
});

test('every link is https or an anchor on the page', () => {
  for (const [, href] of body.matchAll(/href="([^"]*)"/g)) {
    if (href.startsWith('#')) assert.match(body, new RegExp(`id="${href.slice(1)}"`), href);
    else assert.match(href, /^https:\/\//, href);
  }
});

test('a Claude subscription is an equal way: the page never says it is not enough', () => {
  assert.doesNotMatch(body, /not enough|no key for it/i);
  assert.match(section('start'), /paid API key from Anthropic or OpenAI, or a Claude Pro\/Max subscription/);
});

test('no personal data: no e-mail address, phone number or server address', () => {
  const text = body.replace(/(?:src|srcset)="[^"]*"/g, '');
  assert.doesNotMatch(text, /[\w.+-]+@[\w-]+\.[\w.]+/);
  assert.doesNotMatch(text, /\+?\d[\d ()-]{8,}\d/);
  assert.doesNotMatch(text, /\b\d{1,3}(\.\d{1,3}){3}\b|suslik\.example\.net/);
});
