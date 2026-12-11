// SPDX-License-Identifier: AGPL-3.0-only
// "Stop forwarding …": the assistant pauses one of his add-ons (off needs no signature), never a catalog connector, and
// never turns one on; Suslik's own notice about an add-on (it paused it at its daily limit) reads as Suslik's.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { Connectors } from '../src/connectors.js';

function fake (answers = {}) {
  const calls = [];
  const client = { enabled: true, call: async (method, p, body) => { calls.push([method, p, body]); return answers[p] ?? { on: false }; } };
  return { calls, client };
}

test('the assistant pauses his add-on with off, and only an add-on', async () => {
  const { calls, client } = fake();
  const c = new Connectors({ client });
  assert.deepEqual(await c.pause('my-mail-forward'), { ok: true, id: 'my-mail-forward', on: false });
  assert.deepEqual(calls, [['PUT', '/v1/connectors/my-mail-forward', { on: false }]]);
  await assert.rejects(c.pause('oura'), /Only his own add-ons/);
  await assert.rejects(c.pause('../x'), /No such connector/);
  assert.equal(calls.length, 1);
});

test('a notice is Suslik\'s word about the add-on, an add-on message stays the add-on\'s', async () => {
  const items = [];
  const { client } = fake({ '/v1/connectors/addon-messages': { messages: [
    { id: 'my-mail-forward', title: 'Airline mail forward', body: 'Suslik paused this add-on: …', at: 1, notice: true },
    { id: 'my-mail-forward', title: 'Airline mail forward', body: 'Hello', at: 2 },
  ] } });
  const c = new Connectors({ client, notify: async (u, b) => { items.push(b); } });
  assert.equal(await c.deliverAddonMessages(), 2);
  assert.deepEqual(items.map((i) => [i.title, i.priority]), [['Your add-on Airline mail forward', 'high'], ['From your add-on Airline mail forward', 'normal']]);
});

test('the bot listener has a pause route for add-ons and no route that approves or turns one on', async () => {
  const fs = await import('node:fs');
  const src = fs.readFileSync(new URL('../src/connectors.js', import.meta.url), 'utf8');
  const routes = src.split('\n').filter((l) => /app\.(get|post|put|delete)\('\/internal\/connectors/.test(l));
  assert.ok(routes.some((r) => r.includes("'/internal/connectors/:id/pause'")));
  assert.ok(!routes.some((r) => /approve|\/on'/.test(r)));
});
