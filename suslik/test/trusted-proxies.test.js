// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import Fastify from 'fastify';
import { trustedProxies } from '../src/trusted-proxies.js';
import { loadConfig } from './test-config.js';
import { buildServer } from '../src/server.js';

/** The client address Fastify sees for a request from `from` carrying X-Forwarded-For `xff`. */
async function seen (app, from, xff) {
  const r = await app.inject({ url: '/ip', remoteAddress: from, headers: xff ? { 'x-forwarded-for': xff } : {} });
  return r.body;
}
function appWith (trust) {
  const app = Fastify({ trustProxy: trust });
  app.get('/ip', async (req) => req.ip);
  return app;
}

test('by default only loopback may forward: a docker-network peer cannot pick its address', async () => {
  const config = loadConfig({});
  assert.deepEqual(config.trustedProxies, ['127.0.0.1', '::1']);
  const app = appWith(trustedProxies(config.trustedProxies).trust);
  assert.equal(await seen(app, '172.20.0.9', '1.2.3.4'), '172.20.0.9', 'an untrusted peer is the client itself');
  assert.equal(await seen(app, '127.0.0.1', '1.2.3.4'), '1.2.3.4');
  assert.equal(await seen(app, '::ffff:127.0.0.1', '1.2.3.4'), '1.2.3.4', 'IPv4-mapped loopback');
});

test('the server uses the configured list', async () => {
  const config = loadConfig({ SUSLIK_SECRET_KEY: '00'.repeat(32) });
  const app = buildServer({ config, auth: {}, bridge: { on () {} }, store: {} });
  app.get('/ip', async (req) => req.ip);
  assert.equal(await seen(app, '172.20.0.9', '1.2.3.4'), '172.20.0.9');
  await app.close();
});

test('CIDRs, and names resolved at start and re-resolved', async () => {
  let addr = '172.20.0.3';
  const lookup = async (name) => (name === 'caddy' ? [{ address: addr, family: 4 }] : Promise.reject(Object.assign(new Error('x'), { code: 'ENOTFOUND' })));
  const p = trustedProxies(['10.0.0.0/8', 'caddy', 'missing'], { lookup, refreshMs: 0 });
  assert.deepEqual(await p.ready, ['172.20.0.3']);
  const app = appWith(p.trust);
  assert.equal(await seen(app, '10.9.8.7', '5.6.7.8'), '5.6.7.8');
  assert.equal(await seen(app, '172.20.0.3', '172.20.0.1'), '172.20.0.1', 'the proxy container by name');
  assert.equal(await seen(app, '172.20.0.3', '9.9.9.9, 5.5.5.5'), '5.5.5.5', 'the rightmost untrusted hop: a spoofed left entry is ignored');
  assert.equal(await seen(app, '172.20.0.4', '1.1.1.1'), '172.20.0.4', 'a neighbour on the same network is not trusted');
  addr = '172.20.0.7';
  await p.refresh();
  assert.equal(await seen(app, '172.20.0.3', '1.1.1.1'), '172.20.0.3', 'the old address is dropped');
  assert.equal(await seen(app, '172.20.0.7', '1.1.1.1'), '1.1.1.1', 'the new one is trusted');
  p.stop();
});

test('the bot listener binds loopback unless told otherwise; the image sets it for the docker network', async () => {
  const fs = await import('node:fs');
  assert.equal(loadConfig({}).botHost, '127.0.0.1');
  assert.equal(loadConfig({ SUSLIK_BOT_HOST: '0.0.0.0' }).botHost, '0.0.0.0');
  const main = fs.readFileSync(new URL('../src/main.js', import.meta.url), 'utf8');
  assert.match(main, /bot\.listen\(\{ port: config\.botPort, host: config\.botHost \}\)/);
  assert.match(fs.readFileSync(new URL('../Dockerfile', import.meta.url), 'utf8'), /SUSLIK_BOT_HOST=0\.0\.0\.0/);
});
