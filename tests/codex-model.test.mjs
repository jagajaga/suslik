// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { PassThrough } from 'node:stream';
import { checkModel } from '../openclaw/bin/codex-model.mjs';

const model = 'gpt-6.3-astra';
const profile = { provider: 'openai', type: 'oauth', accountId: 'test', access: 'test' };
function client (type, data) {
  const stdout = new PassThrough();
  return { stdout, stdin: { write (line) {
    const { method, id } = JSON.parse(line);
    if (!id) return;
    const result = method === 'account/read' ? { account: { type } } : { data };
    stdout.write(JSON.stringify({ id, result }) + '\n');
  } } };
}

test('the subscription must advertise the exact visible model', async () => {
  assert(await checkModel(client('chatgpt', [{ id: model }]), profile, model));
  assert(!await checkModel(client('chatgpt', [{ id: 'gpt-6.1-terra' }]), profile, model));
  assert(!await checkModel(client('chatgpt', [{ id: model, hidden: true }]), profile, model));
  assert(!await checkModel(client('apiKey', [{ id: model }]), profile, model));
  assert(!await checkModel(client('chatgpt', [{ id: model }]), { ...profile, type: 'api_key' }, model));
});
