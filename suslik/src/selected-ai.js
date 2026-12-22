// SPDX-License-Identifier: AGPL-3.0-only
// A local request has no provider, credential, tool list or external destination.
import { readFileSync } from 'node:fs';
import { createConnection } from 'node:net';
import { join } from 'node:path';

export async function selectedMessages (directory, body) {
  const route = JSON.parse(readFileSync(join(directory, 'selected-ai.json'), 'utf8'));
  const schema = body.output_config?.format?.schema;
  const prompt = [body.system, ...body.messages.map(m => m.content)]
    .map(x => typeof x === 'string' ? x : JSON.stringify(x)).join('\n\n') +
    (schema ? '\nReturn only JSON matching this schema.\n' + JSON.stringify(schema) : '');
  const line = JSON.stringify({ generation: route.generation, prompt }) + '\n';
  if (Buffer.byteLength(line) > 2000000) throw new Error('Model input too large');
  const response = await new Promise((resolve, reject) => {
    const socket = createConnection(join(directory, 'selected-ai.sock'));
    const timer = setTimeout(() => socket.destroy(new Error('Model timeout')), 205000);
    let response = '';
    socket.setEncoding('utf8');
    socket.once('connect', () => socket.write(line));
    socket.on('data', chunk => {
      response += chunk;
      if (response.length > 2000000) socket.destroy(new Error('Model response too large'));
    });
    socket.once('error', reject);
    socket.once('end', () => resolve(response));
    socket.once('close', () => clearTimeout(timer));
  });
  const result = JSON.parse(response);
  if (!result.text || result.model !== route.model || result.runtime !== route.runtime) throw new Error('Selected model unavailable');
  return {
    via: route.mode, model: route.model, stop_reason: 'end_turn', content: [{ type: 'text', text: result.text }],
    usage: { input_tokens: result.usage?.input || 0, output_tokens: result.usage?.output || 0 }
  };
}
