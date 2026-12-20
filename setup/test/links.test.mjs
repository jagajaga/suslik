// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { anchor, safeLink } from '../src/links.js';

const fakeDoc = () => {
  const attrs = {};
  const a = { attrs, href: null, text: null, setAttribute: (k, v) => { attrs[k] = v; }, set textContent(v) { a.text = v; } };
  return { a, doc: { createElement: (tag) => { assert.equal(tag, 'a'); return a; } } };
};

test('safeLink allows the app link and the listed hosts', () => {
  for (const u of [
    'suslik://pair?server=https%3A%2F%2F203-0-113-7.sslip.io&code=ABCD2345',
    'https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.zip',
    'https://console.hetzner.cloud/projects', 'https://cloud.digitalocean.com/account/api/tokens',
    'https://console.anthropic.com/settings/limits', 'https://platform.openai.com/settings',
    'https://claude.ai/oauth/authorize?x=1', 'https://auth.openai.com/device',
  ]) assert.equal(safeLink(u), u);
});

test('safeLink refuses javascript: and other hosts', () => {
  for (const u of [
    'javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'data:text/html,x', 'http://github.com/jagajaga/x',
    'https://github.com/other/x', 'https://github.com.evil.example/jagajaga/', 'https://evil.example/https://claude.ai/',
    'https://claude.ai@evil.example/', 'https://claude.ai\\@evil.example/', 'suslik://other?x=1', 'suslik://pair', ' https://claude.ai/x',
    'https://claude.ai/x y', 'https://claude.ai/\nx', 'https://claude.ai/ x', '', null, undefined, 42, {},
  ]) assert.equal(safeLink(u), null, String(u));
});

test('anchor sets text as text, rel, and a target only for https', () => {
  const web = fakeDoc();
  const el = anchor('<b>Open</b>', 'https://claude.ai/x', web.doc);
  assert.equal(el, web.a);
  assert.equal(el.text, '<b>Open</b>');
  assert.equal(el.href, 'https://claude.ai/x');
  assert.deepEqual(web.a.attrs, { rel: 'noopener noreferrer', target: '_blank' });
  const app = fakeDoc();
  anchor('Open in the app', 'suslik://pair?code=X', app.doc);
  assert.deepEqual(app.a.attrs, { rel: 'noopener noreferrer' });
});

test('anchor makes nothing for an unsafe url', () => {
  const w = fakeDoc();
  assert.equal(anchor('x', 'javascript:alert(1)', w.doc), null);
  assert.equal(w.a.href, null);
});

test('the new server\'s one-time Google link is allowed on its own path and shape only', () => {
  const ok = 'https://k7m2qx-203-0-113-7.sslip.io/api/v1/connect/google/from-setup?t=' + 'a'.repeat(43) + '&parts=gmail,calendar';
  assert.equal(safeLink(ok), ok);
  const all = ok.split('&parts=')[0];
  assert.equal(safeLink(all), all);
  for (const bad of [
    all + '&parts=', all + '&other=1', all + '#x', ok + ',drive', ok.replace('https://', 'http://'), ok.replace('k7m2qx', 'user@k7m2qx'),
    ok.replace('.sslip.io', '.sslip.io:8443'), ok.replace('from-setup', 'callback'), ok.replace('a'.repeat(43), 'a'.repeat(42)),
    ok + '#x', ok.replace('?t=', '?x=1&t='), 'https://evil.example/?' + ok,
  ]) assert.equal(safeLink(bad), null, bad);
});
