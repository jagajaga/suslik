// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:net';
import { once } from 'node:events';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { claudeMessages, hasClaude } from '../src/claude.js';
import { loadConfig } from './test-config.js';
import { OWNER_ID } from '../src/auth.js';

test('selected model is owner-only and never retries a failed request on an API key', async t => {
  const selectedDir = mkdtempSync(join(tmpdir(), 'suslik-ai-'));
  const ai = { selectedDir, anthropicKey: 'unused' };
  const body = { messages: [{ role: 'user', content: 'hello' }] };
  const route = { generation: 'a', mode: 'codex', runtime: 'codex', model: 'openai/gpt-5.5' };
  writeFileSync(join(selectedDir, 'selected-ai.json'), JSON.stringify(route));
  let runtime = route.runtime;
  const server = createServer(socket => socket.once('data', data => {
    assert.deepEqual(Object.keys(JSON.parse(data)).sort(), ['generation', 'prompt']);
    socket.end(JSON.stringify({ ...route, runtime, text: 'reply' }));
  }));
  server.listen(join(selectedDir, 'selected-ai.sock'));
  await once(server, 'listening');
  t.after(() => {
    server.close();
    rmSync(selectedDir, { recursive: true, force: true });
  });
  const fetch = t.mock.fn();
  const ask = userId => claudeMessages(fetch, ai, body, { userId });
  assert.equal(hasClaude(ai, OWNER_ID), true);
  assert.equal(hasClaude(ai, OWNER_ID + 1), false);
  await assert.rejects(ask(OWNER_ID + 1), /owner-only/);
  await assert.rejects(ask(undefined), /owner-only/);
  assert.equal((await ask(OWNER_ID)).content[0].text, 'reply');
  runtime = 'openclaw';
  await assert.rejects(ask(OWNER_ID), /unavailable/);
  assert.equal(fetch.mock.callCount(), 0);
});


test('new calls follow the global account instead of pinning the startup model', () => {
  const env = { SUSLIK_LIVE_MODEL: 'anthropic/old' };
  assert.equal(loadConfig(env).live.model, 'anthropic/old');
  const cfg = loadConfig({ ...env, SUSLIK_GLOBAL_AI_MODE: 'codex' });
  assert.equal(cfg.live.model, undefined);
});
