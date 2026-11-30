// SPDX-License-Identifier: AGPL-3.0-only
// The landing page builds into one self-contained file that says what a new user needs and links to
// the apps, loads nothing from anywhere, and carries no personal data. Its look is held to
// suslik/assets/look.css by setup/test/look.test.mjs.
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { execFileSync } from 'node:child_process';
import { test } from 'node:test';
import { build } from '../build.mjs';

const page = build();
const body = page.replace(/<style>[\s\S]*?<\/style>/, '').replace(/src="data:[^"]*"/g, 'src="data:"');

test('the command line writes dist/index.html, the same page', () => {
  const out = mkdtempSync(join(tmpdir(), 'site-'));
  try {
    execFileSync(process.execPath, [join(import.meta.dirname, '../build.mjs'), '--out', out]);
    assert.equal(readFileSync(join(out, 'index.html'), 'utf8'), page);
  } finally { rmSync(out, { recursive: true, force: true }); }
});

test('the page wears the look and offers light and dark', () => {
  assert.ok(page.includes(readFileSync(join(import.meta.dirname, '../../suslik/assets/look.css'), 'utf8')));
  assert.match(page, /<html lang="en" class="schemes">/);
  assert.doesNotMatch(page, /\{\{[A-Z_]+\}\}/);
});

test('it covers what a new user needs', () => {
  for (const id of ['what', 'need', 'install', 'apps', 'privacy', 'faq']) assert.match(body, new RegExp(`id="${id}`), id);
  assert.ok(body.includes('./install'), 'the install command');
  assert.ok(body.includes('href="https://testflight.apple.com/join/ABY4YEQX"'), 'iPhone');
  assert.ok(body.includes('href="https://github.com/jagajaga/suslik-android/releases/latest/download/suslik.apk"'), 'Android');
  assert.ok(body.includes('href="https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.zip"'), 'Mac');
});

test('it loads nothing: no script, no stylesheet, no remote image; a CSP that says so', () => {
  assert.doesNotMatch(page, /<script|<link |<iframe|@import/i);
  assert.doesNotMatch(page, /\bsrc="(?!data:)/);
  assert.doesNotMatch(page, /url\((?!data:)/);
  assert.match(page, /Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:/);
});

test('every link is https or an anchor on the page', () => {
  for (const [, href] of body.matchAll(/href="([^"]*)"/g)) {
    if (href.startsWith('#')) assert.match(body, new RegExp(`id="${href.slice(1)}"`), href);
    else assert.match(href, /^https:\/\//, href);
  }
});

test('no personal data: no e-mail address, phone number or server address', () => {
  assert.doesNotMatch(body, /[\w.+-]+@[\w-]+\.[\w.]+/);
  assert.doesNotMatch(body, /\+?\d[\d ()-]{8,}\d/);
  assert.doesNotMatch(body, /\b\d{1,3}(\.\d{1,3}){3}\b|suslik\.example\.net/);
});
