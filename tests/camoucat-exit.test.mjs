// SPDX-License-Identifier: AGPL-3.0-only
// The Camoucat module's way out (docs/examples/owner-modules/camoucat/image/exit.js): every connection of the browser
// goes through a relay that lets it out only while the exit node is in the owner's country, and never to a private
// address. Real sockets on both sides; only the country lookup is given.
import test from 'node:test';
import assert from 'node:assert/strict';
import net from 'node:net';
import { once } from 'node:events';
import { exitGuard, privateHost, relay } from '../docs/examples/owner-modules/camoucat/image/exit.js';

const listen = async (server) => { server.listen(0, '127.0.0.1'); await once(server, 'listening'); return server.address().port; };

// A SOCKS5 proxy that answers every CONNECT and then echoes; it records the hosts it was asked for.
async function upstream (t) {
  const asked = [];
  const open = new Set();
  const server = net.createServer((s) => {
    open.add(s); s.on('close', () => open.delete(s)); s.on('error', () => {});
    s.once('data', () => {
      s.write(Buffer.from([5, 0]));
      s.once('data', (b) => {
        asked.push(b.subarray(5, 5 + b[4]).toString());
        s.write(Buffer.from([5, 0, 0, 1, 0, 0, 0, 0, 0, 0]));
        s.pipe(s);
      });
    });
  });
  const port = await listen(server);
  t.after(() => { for (const s of open) s.destroy(); server.close(); });
  return { asked, port };
}

async function connect (t, port, host) {
  const s = net.connect(port, '127.0.0.1');
  t.after(() => s.destroy());
  s.on('error', () => {});
  s.write(Buffer.from([5, 1, 0]));
  await once(s, 'data');
  s.write(Buffer.concat([Buffer.from([5, 1, 0, 3, host.length]), Buffer.from(host), Buffer.from([1, 187])]));
  const [reply] = await once(s, 'data');
  return { s, code: reply[1] };
}

async function setup (t, lookup, options = {}) {
  const up = await upstream(t);
  const guard = exitGuard({ lookup, country: 'FR', ttlMs: -1, ...options });
  const server = relay({ guard, host: '127.0.0.1', port: up.port });
  const port = await listen(server);
  t.after(() => server.close());
  return { up, guard, port };
}

test('a connection goes out while the exit is in the country, and carries bytes both ways', async (t) => {
  const { up, port } = await setup(t, async () => ({ country: 'FR' }));
  const { s, code } = await connect(t, port, 'example.com');
  assert.equal(code, 0);
  s.write('hello');
  assert.equal(String((await once(s, 'data'))[0]), 'hello');
  assert.deepEqual(up.asked, ['example.com']);
});

test('no connection leaves from another country, or when the exit cannot be looked up', async (t) => {
  for (const lookup of [async () => ({ country: 'DE' }), async () => { throw new Error('timed out'); }]) {
    const { up, port } = await setup(t, lookup);
    assert.equal((await connect(t, port, 'example.com')).code, 2);
    assert.deepEqual(up.asked, []);
  }
});

test('open connections are cut once the exit moves to another country', async (t) => {
  let country = 'FR';
  const { guard, port } = await setup(t, async () => ({ country }));
  const { s } = await connect(t, port, 'example.com');
  country = 'DE';
  await assert.rejects(guard.check(), /leaves from DE, not FR/);
  await once(s, 'close');
});

test('one lookup serves the connections of a page, until it is old', async () => {
  let lookups = 0;
  let now = 0;
  const guard = exitGuard({ lookup: async () => { lookups++; return { country: 'FR' }; }, country: 'FR', ttlMs: 10, now: () => now });
  await Promise.all([guard.check(), guard.check()]);
  await guard.check();
  assert.equal(lookups, 1);
  now = 11;
  await guard.check();
  assert.equal(lookups, 2);
});

test('a refusal is asked again soon, so a try right after switching the exit node on works', async () => {
  let country = 'DE';
  let now = 0;
  let lookups = 0;
  const guard = exitGuard({ lookup: async () => { lookups++; return { country }; }, country: 'FR', now: () => now });
  await assert.rejects(guard.check());
  country = 'FR';
  now = 1000;
  await assert.rejects(guard.check());                 // a page's many connections do not each ask
  assert.equal(lookups, 1);
  now = 2001;
  await guard.check();
});

test('a private address or a name of the stack is refused before it leaves', async (t) => {
  const { up, port } = await setup(t, async () => ({ country: 'FR' }));
  assert.equal((await connect(t, port, '10.213.7.2')).code, 2);
  assert.deepEqual(up.asked, []);
  for (const h of ['127.0.0.1', '10.0.0.1', '172.20.0.1', '192.168.1.1', '169.254.169.254', '100.77.109.82', '0.0.0.0',
    '::1', '::', 'fd7a:115c:a1e0::1', 'fe80::1', '::ffff:10.0.0.1', 'localhost', 'openclaw-gateway', 'linkedin-mcp.modules',
    'raspberrypi.tail1.ts.net', 'printer.local', 'router.lan', 'x.internal', 'openclaw-gateway.']) {
    assert.equal(privateHost(h), true, h);
  }
  for (const h of ['example.com', 'example.com.', '1.1.1.1', '172.32.0.1', '100.128.0.1', '2606:4700::1111', 'lan.example.fr']) {
    assert.equal(privateHost(h), false, h);
  }
});
