// SPDX-License-Identifier: AGPL-3.0-only
// Camoucat's own MCP server (camoucore/mcp) over HTTP, for connectors-proxy: upstream's command speaks stdio only and
// takes no proxy. Every browser it opens goes through the relay in exit.js, with the exit's timezone, language and
// position. One MCP client is one server with its own browsers; a client idle for IDLE_MS loses them.
import { createHash, randomUUID, timingSafeEqual } from 'node:crypto';
import { readFileSync } from 'node:fs';
import http from 'node:http';
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js';
import { proxyExitGeo } from 'camoucore/ip.js';
import { createServer, loadLauncher } from 'camoucore/mcp';
import { CaptchaKrakenSolver } from 'captchakraken';
import { z } from 'zod';
import { addSolveCaptcha, launched } from './captcha.js';
import { exitGuard, relay } from './exit.js';

const PORT = 8000;
const RELAY_PORT = 1055;
const IDLE_MS = 30 * 60_000;
const WATCH_MS = 15_000;
const MAX_BROWSERS = 3;
const { EXIT_PROXY_HOST = 'ts-openclaw', EXIT_PROXY_PORT = '1055',
  EXIT_COUNTRY = 'FR', EXIT_LOCALE, TOKEN_FILE = '/run/camoucat-token',
  CAPTCHA_KEY_FILE = '/run/captcha-key',
  CAPTCHA_URL = 'https://api.captchakraken.com/v1', CAPTCHA_TIMEOUT_S = '45' } = process.env;

const digest = (text) => createHash('sha256').update(text).digest();
const key = digest(`Bearer ${readFileSync(TOKEN_FILE, 'utf8').trim()}`);

const guard = exitGuard({ lookup: () => proxyExitGeo(`socks5h://${EXIT_PROXY_HOST}:${EXIT_PROXY_PORT}`), country: EXIT_COUNTRY });
relay({ guard, host: EXIT_PROXY_HOST, port: Number(EXIT_PROXY_PORT) }).listen(RELAY_PORT, '127.0.0.1');

const { launcher, browserType } = await loadLauncher('camoucore/camoucat');
let browsers = 0;
const throughTheExit = {
  PRODUCT: launcher.PRODUCT,
  async NewBrowser (type, options) {
    if (browsers >= MAX_BROWSERS) throw new Error(`${MAX_BROWSERS} browsers are open already. Close one with session_close.`);
    browsers++;
    try {
      await guard.check();
      const browser = await launcher.NewBrowser(type, {
        ...options, proxy: { server: `socks5://127.0.0.1:${RELAY_PORT}` }, geoip: true, ...(EXIT_LOCALE && { locale: EXIT_LOCALE }),
      });
      browser.once('disconnected', () => { browsers--; });
      launched(browser);
      return browser;
    } catch (e) {
      browsers--;
      throw e;
    }
  },
};

// Open pages keep their connections, so the exit is looked at while any browser is open, not only for a new connection.
setInterval(() => { if (browsers) guard.check().catch((e) => console.error(e.message)); }, WATCH_MS);

const solver = ({ apiKey, timeoutMs }) => new CaptchaKrakenSolver({
  apiKey, baseUrl: CAPTCHA_URL, overallSolveTimeoutMs: timeoutMs, pythonCommand: '/app/captcha-python',
});

const clients = new Map();
async function drop (id) {
  const client = clients.get(id);
  clients.delete(id);
  await client?.closeAll();
}
setInterval(() => {
  for (const [id, c] of clients) if (!c.busy && Date.now() - c.seen > IDLE_MS) drop(id).catch((e) => console.error(e.message));
}, 60_000);

async function open () {
  const { server, closeAll } = createServer(throughTheExit, browserType);
  addSolveCaptcha(server, {
    solver, keyFile: CAPTCHA_KEY_FILE, timeoutMs: Number(CAPTCHA_TIMEOUT_S) * 1000,
    sessionId: z.string().describe('From session_open.'),
  });
  const transport = new StreamableHTTPServerTransport({
    sessionIdGenerator: randomUUID,
    onsessioninitialized: (id) => { clients.set(id, { transport, closeAll, seen: Date.now(), busy: 0 }); },
    onsessionclosed: drop,
  });
  await server.connect(transport);
  return transport;
}

const refuse = (res, status, message) => res.writeHead(status, { 'content-type': 'application/json' })
  .end(JSON.stringify({ jsonrpc: '2.0', id: null, error: { code: -32000, message } }));

http.createServer(async (req, res) => {
  try {
    if (!timingSafeEqual(digest(req.headers.authorization ?? ''), key)) return void refuse(res, 401, 'Wrong key');
    if (req.url !== '/mcp') return void refuse(res, 404, 'Not found');
    const id = req.headers['mcp-session-id'];
    if (!id) return void await (await open()).handleRequest(req, res);
    const client = clients.get(id);
    if (!client) return void refuse(res, 404, 'Session not found');      // the client then starts a new one
    client.seen = Date.now();
    if (req.method === 'POST') {
      client.busy++;
      res.once('close', () => { client.busy--; client.seen = Date.now(); });
    }
    await client.transport.handleRequest(req, res);
  } catch (e) {
    console.error(e);
    if (!res.headersSent) refuse(res, 500, 'Internal error');
  }
}).listen(PORT, '0.0.0.0', () => console.error(`Camoucat MCP on ${PORT}, exit country ${EXIT_COUNTRY}`));

process.once('SIGTERM', async () => {
  await Promise.allSettled([...clients.keys()].map(drop));
  process.exit(0);
});
