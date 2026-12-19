// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import Fastify from 'fastify';
import { registerMcpCallback } from '../src/connectors.js';

test('MCP callback forwards only one state and code to the configured gateway', async t => {
  const app = Fastify();
  t.after(() => app.close());
  const calls = [];
  let status = 200;
  registerMcpCallback(app, 'wss://gateway.example:1234/ws', async (url, opts) => {
    calls.push([url.href, opts.redirect]);
    if (!status) throw new Error('private');
    return new Response('private', { status });
  });
  const get = q => app.inject('/oauth/mcp/callback?' + q);
  for (const q of ['code=x', 'state=x', 'state=x&code=y&error=no', 'state=x&state=y&code=z', 'code=x&code=y&state=z']) {
    assert.equal((await get(q)).statusCode, 400);
  }
  assert.equal(calls.length, 0);
  const ok = await get('state=abcdef&code=a%26b&next=https://other.example');
  assert.equal(ok.statusCode, 200);
  assert.equal(ok.headers['cache-control'], 'no-store');
  assert.equal(ok.headers['referrer-policy'], 'no-referrer');
  assert.deepEqual(calls, [['https://gateway.example:1234/oauth/mcp/callback?state=abcdef&code=a%26b', 'error']]);
  for (status of [404, 400, 302, 0]) {
    const result = await get('state=abcdef&code=secret');
    assert.equal(result.statusCode, 400);
    assert.doesNotMatch(result.body, /private|secret|abcdef/);
  }
});

test('the MCP skill gives the owner a native sign-in link and separate answers', async () => {
  const { readFileSync } = await import('node:fs');
  const { normalizeCard, validateAnswer } = await import('../src/cards.js');
  const skill = readFileSync(new URL('../../openclaw/skills/mcp-oauth-connect/SKILL.md', import.meta.url), 'utf8');
  const url = 'https://accounts.google.com/o/oauth2/v2/auth?state=xyz&redirect_uri=https%3A%2F%2Fexample.org%2Foauth%2Fmcp%2Fcallback';
  const card = normalizeCard(JSON.parse(skill.split('```json')[1].split('```')[0].replace('AUTHORIZATION_URL', url)));
  assert.equal(card.options[0].url, url);
  assert.equal(card.options[0].style, 'primary');
  assert.throws(() => validateAnswer(card, { action: 'option', option: 'signin' }));
  assert.equal(validateAnswer(card, { action: 'option', option: 'check' }).option, 'check');
  assert.deepEqual(card.options.filter(o => !o.url).map(o => o.id), ['check', 'cancel']);
});
