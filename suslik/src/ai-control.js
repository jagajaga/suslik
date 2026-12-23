// SPDX-License-Identifier: AGPL-3.0-only
// Only the app's owner endpoints can issue a link. Never add it to the bot catalog.
import { LOOK, MASCOT } from './pair-page.js';
import { aiControlSocket } from './config.js';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { createConnection } from 'node:net';

const valid = t => typeof t === 'string' && /^[\w-]{43}$/.test(t);
const modes = ['codex', 'claude', 'codex-key', 'claude-key'];
const asset = file => readFileSync(new URL('../assets/ai-control.' + file, import.meta.url), 'utf8');
const css = LOOK + '\n' + asset('css');
const choices = readFileSync(new URL('../assets/choice-list.js', import.meta.url), 'utf8');
const script = choices + '\n' + asset('js');
const hash = s => createHash('sha256').update(s).digest('base64');
const page = asset('html').replace('MASCOT', () => MASCOT).replace('/* css */', () => css).replace('/* js */', () => script);

function host (data) {
  return new Promise((resolve, reject) => {
    const socket = createConnection(aiControlSocket());
    let response = '';
    socket.setTimeout(4000, () => socket.destroy(Error()));
    socket.on('error', reject);
    socket.on('connect', () => socket.write(JSON.stringify(data) + '\n'));
    socket.on('data', chunk => {
      response += chunk;
      if (response.length > 1024) socket.destroy(Error());
    });
    socket.on('end', () => {
      try { resolve(JSON.parse(response)); } catch { reject(Error()); }
    });
  });
}

export async function aiAccount (callback) {
  if (!aiControlSocket() || !/^https:\/\/[^?#]+\/api\/v1\/connect\/(google|oauth)\/callback$/.test(callback)) return null;
  try {
    const { ticket } = await host({ action: 'issue' });
    if (!valid(ticket)) return null;
    const url = callback.replace(/\/(google|oauth)\/callback$/, '/ai#' + ticket);
    return {
      id: 'suslik-ai', title: 'AI account', kind: 'keys', source: 'builtin', state: 'connected', on: true,
      blurb: 'Choose Codex or Claude for chats, agents and memory.',
      detail: 'One account for all of Suslik.', link: { title: 'Choose AI account', url },
    };
  } catch { return null; }
}

export function registerAiControl (app, connectors) {
  if (!aiControlSocket()) return;
  app.get('/api/v1/connect/ai', async (_, reply) => reply
    .header('Cache-Control', 'no-store')
    .header('Referrer-Policy', 'no-referrer')
    .header('X-Content-Type-Options', 'nosniff')
    .header('Content-Security-Policy', "default-src 'none'; img-src data:; script-src 'sha256-" + hash(script) +
      "'; style-src 'sha256-" + hash(css) + "'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    .type('text/html; charset=utf-8').send(page));
  app.post('/api/v1/connect/ai', { bodyLimit: 256 }, async (req, reply) => {
    reply.header('Cache-Control', 'no-store');
    const { action, ticket, mode, circle } = req.body || {};
    if (!connectors?.enabled || !valid(ticket) || !['open', 'status', 'connect', 'use', 'circle'].includes(action) ||
        (action === 'use' && !modes.includes(mode))) return { error: 'expired' };
    if (connectors.limiter.take('ai:' + req.ip, 90, 60000)) return reply.code(429).send({ error: 'busy' });
    if (action === 'circle' && (!Array.isArray(circle?.order) || circle.order.length > modes.length ||
        circle.order.some(id => !modes.includes(id)))) return { error: 'invalid_circle' };
    try { return await host({ action, ticket, circle: action === 'circle' ? circle : undefined, mode: action === 'use' ? mode : undefined }); }
    catch { return reply.code(503).send({ error: 'unavailable' }); }
  });
}
