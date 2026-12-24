// SPDX-License-Identifier: AGPL-3.0-only
// The browser's only way out: a SOCKS5 relay on the container's loopback in front of the stack's Tailscale proxy.
// That proxy's exit node is switched by the owner (the exit-node skill), and with it off the proxy leaves from the
// server. So the relay lets a connection out only while the exit is in the wanted country, and cuts the open ones
// when it moves. It also refuses private addresses, which the Tailscale proxy could reach.
import net from 'node:net';

const PRIVATE = new net.BlockList();
for (const [address, bits] of [['0.0.0.0', 8], ['10.0.0.0', 8], ['100.64.0.0', 10], ['127.0.0.0', 8], ['169.254.0.0', 16],
  ['172.16.0.0', 12], ['192.168.0.0', 16], ['198.18.0.0', 15], ['224.0.0.0', 3]]) PRIVATE.addSubnet(address, bits, 'ipv4');
for (const [address, bits] of [['::', 127], ['fc00::', 7], ['fe80::', 10], ['ff00::', 8]]) PRIVATE.addSubnet(address, bits, 'ipv6');
const REFUSAL_MS = 2000;
const PRIVATE_NAME = /(^|\.)(localhost|local|lan|internal|modules|home\.arpa|ts\.net)$/;

/** Whether `host` is an address or a name of a private network: the stack's, the tailnet's or a home's. */
export function privateHost (host) {
  const name = host.toLowerCase().replace(/\.$/, '');
  const family = net.isIP(name);
  if (family) return PRIVATE.check(name, family === 6 ? 'ipv6' : 'ipv4');
  return !name.includes('.') || PRIVATE_NAME.test(name);
}

/**
 * Where the exit is: `lookup()` answers {country}. check() throws unless it is `country`; an answer serves ttlMs, a
 * refusal two seconds at most: the owner may just have switched the exit node on. */
export function exitGuard ({ lookup, country, ttlMs = 15_000, now = Date.now }) {
  const cuts = new Set();
  let last;
  async function ask () {
    let found;
    try {
      found = (await lookup()).country;
    } catch (e) {
      throw new Error(`The exit node does not answer, so nothing was sent (${e.message}).`);
    }
    if (found === country) return;
    for (const cut of cuts) cut();
    throw new Error(`The browser's traffic leaves from ${found}, not ${country}, so nothing was sent. ` +
      'Switch the exit node on (the exit-node skill), then try again.');
  }
  return {
    cuts,
    check () {
      if (!last || now() - last.at > last.ttlMs) {
        const asked = { at: now(), ttlMs, answer: ask() };
        asked.answer.catch(() => { asked.ttlMs = Math.min(ttlMs, REFUSAL_MS); });
        last = asked;
      }
      return last.answer;
    },
  };
}

/** Reads exactly n bytes, leaving the rest in the socket. */
async function read (socket, n) {
  for (;;) {
    const bytes = socket.read(n);
    if (bytes?.length === n) return bytes;
    if (bytes || socket.readableEnded || socket.destroyed) throw new Error('closed early');
    await new Promise((resolve) => {
      const done = () => { for (const e of ['readable', 'end', 'close']) socket.off(e, done); resolve(); };
      for (const e of ['readable', 'end', 'close']) socket.on(e, done);
    });
  }
}

/** The address of a SOCKS5 request or reply after its first three bytes: the raw bytes, and the host they name. */
async function readAddress (socket) {
  const type = await read(socket, 1);
  if (type[0] === 3) {
    const size = await read(socket, 1);
    const name = await read(socket, size[0]);
    return { raw: Buffer.concat([type, size, name, await read(socket, 2)]), host: name.toString('latin1') };
  }
  if (type[0] !== 1 && type[0] !== 4) throw new Error('unknown address type');
  const ip = await read(socket, type[0] === 1 ? 4 : 16);
  const host = type[0] === 1 ? ip.join('.') : ip.toString('hex').match(/.{4}/g).join(':');
  return { raw: Buffer.concat([type, ip, await read(socket, 2)]), host };
}

const REFUSED = 2;
const reply = (code) => Buffer.from([5, code, 0, 1, 0, 0, 0, 0, 0, 0]);

/** The relay (a net.Server): SOCKS5 CONNECT only, passed on to the proxy at host:port. */
export function relay ({ guard, host, port }) {
  return net.createServer(async (client) => {
    const up = new net.Socket();
    const cut = () => { client.destroy(); up.destroy(); };
    for (const s of [client, up]) { s.on('error', cut); s.on('close', cut); }
    // a paused socket never sees the other side close, so a refused one is closed here once the answer is out
    const refuse = (code) => void client.end(reply(code), cut);
    client.on('close', () => guard.cuts.delete(cut));
    try {
      const [, methods] = await read(client, 2);
      await read(client, methods);
      client.write(Buffer.from([5, 0]));
      const [, command] = await read(client, 3);
      const target = await readAddress(client);
      if (command !== 1) return refuse(7);
      if (privateHost(target.host)) return refuse(REFUSED);
      try {
        await guard.check();
      } catch {
        return refuse(REFUSED);
      }
      if (client.destroyed) return;
      guard.cuts.add(cut);
      up.connect(port, host);
      up.write(Buffer.from([5, 1, 0]));
      await read(up, 2);
      up.write(Buffer.concat([Buffer.from([5, 1, 0]), target.raw]));
      const head = await read(up, 3);
      const bound = await readAddress(up);
      client.write(Buffer.concat([head, bound.raw]));
      if (head[1] !== 0) return void client.end(cut);
      client.pipe(up);
      up.pipe(client);
    } catch {
      cut();
    }
  });
}
