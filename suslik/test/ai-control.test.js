// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:net';
import Fastify from 'fastify';
import { LOOK } from '../src/pair-page.js';
import { registerConnect } from '../src/connect.js';
import { registerAiControl } from '../src/ai-control.js';
import { Extensions } from '../src/extensions.js';

test('only an owner device issues the private link and the browser cannot issue another', async t => {
  const app = Fastify();
  const ticket = 'x'.repeat(43);
  const calls = [];
  const server = createServer(socket => socket.once('data', buf => {
    calls.push(JSON.parse(buf));
    socket.end(JSON.stringify({ ticket }) + '\n');
  }));
  process.env.SUSLIK_AI_CONTROL_SOCKET = '/tmp/ai-control-' + process.pid + '.sock';
  await new Promise(resolve => server.listen(process.env.SUSLIK_AI_CONTROL_SOCKET, resolve));
  t.after(async () => { server.close(); delete process.env.SUSLIK_AI_CONTROL_SOCKET; await app.close(); });
  const base = 'https://example.org/app/api/v1/connect/';
  const connect = { enabled: true, callback: base + 'google/callback', overview: async () => ({ extensions: [] }) };
  const connectors = { enabled: true, callback: base + 'oauth/callback', limiter: { take: () => false } };
  app.addHook('onRequest', async req => { req.device = { user_id: Number(req.headers.user) }; });
  registerConnect(app, connect);
  registerAiControl(app, connectors);
  const url = '/api/v1/connect';
  assert.equal((await app.inject({ url, headers: { user: '2' } })).statusCode, 403);
  const html = (await app.inject({ url: url + '/ai' })).body;
  assert.ok(html.includes(LOOK));
  assert.match(html, /class="mascot"/);
  assert.match(html, /replaceChildren\(renderChoices\(/);
  assert.match(html, /class="button quiet"/);
  const post = payload => app.inject({ url: url + '/ai', method: 'POST', payload });
  for (const payload of [{ action: 'issue', ticket }, { action: 'use', mode: 'other', ticket }, { action: 'open' }]) {
    assert.equal((await post(payload)).json().error, 'expired');
  }
  assert.deepEqual(calls, []);
  const out = (await app.inject({ url, headers: { user: '1' } })).json();
  for (const row of [out.more.connectors[0], out.extensions[0], await new Extensions({ connect, connectors }).one('suslik-ai')]) {
    assert.equal(row.link.url, base + 'ai#' + ticket);
  }
  assert.deepEqual(calls, [{ action: 'issue' }, { action: 'issue' }]);
  assert.equal((await post({ action: 'circle', ticket, circle: { order: ['other'] } })).json().error, 'invalid_circle');
  const circle = { order: ['claude', 'codex'], enabled: true, limits: true, outages: false, paid: false };
  await post({ action: 'circle', ticket, circle, mode: 'extra' });
  assert.deepEqual(calls.at(-1), { action: 'circle', ticket, circle });
  await post({ action: 'use', mode: 'codex', ticket, extra: true });
  assert.deepEqual(calls.at(-1), { action: 'use', mode: 'codex', ticket });
});
