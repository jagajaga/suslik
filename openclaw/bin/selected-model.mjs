// SPDX-License-Identifier: AGPL-3.0-only
// One internal, tool-free model turn. Do not put private evidence in argv, logs or chat.
import { randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { callGatewayFromCli } from '/app/dist/plugin-sdk/gateway-runtime.js';

async function run () {
  const { prompt, model, runtime } = JSON.parse(readFileSync(0, 'utf8'));
  const sessionId = 'model-run-' + randomUUID();
  const reply = await callGatewayFromCli('agent', { json: true }, {
    agentId: 'main', sessionId, sessionKey: 'agent:main:explicit:' + sessionId,
    message: prompt, modelRun: true, promptMode: 'none', cleanupBundleMcpOnRunEnd: true,
    idempotencyKey: randomUUID()
  }, { expectFinal: true, timeoutMs: 180000 });
  const result = reply.result;
  const meta = result?.meta?.agentMeta;
  if (reply.status !== 'ok' || !meta || result.meta.error ||
      meta.provider + '/' + meta.model !== model || meta.agentHarnessId !== runtime ||
      meta.credentialSource?.kind !== 'profile' || meta.fallbackAttempts?.length) throw new Error('route');
  const text = result.payloads.filter(p => !p.isError).map(p => p.text).filter(Boolean).join('\n');
  if (!text) throw new Error('empty');
  return { text, model, runtime, usage: meta.usage, profileHash: meta.authProfileIdHash };
}

run().then(result => process.stdout.write(JSON.stringify(result))).catch(() => { process.exitCode = 1; });
