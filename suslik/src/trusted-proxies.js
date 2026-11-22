// SPDX-License-Identifier: AGPL-3.0-only

// Which peers may speak for the client in X-Forwarded-For (Fastify's trustProxy). Only the reverse proxy in front of
// the gateway: every other peer is the client itself, so a request can't pick its own address (and with it its sign-in
// rate limit and lockout scope) by sending the header. Entries are IPs, CIDRs or host names (a proxy container's name
// on the docker network; resolved at start and every minute, as its address changes when it is recreated).
import dns from 'node:dns';
import net from 'node:net';

const bare = (addr) => String(addr || '').replace(/^::ffff:(?=\d+\.\d+\.\d+\.\d+$)/, '');

/** `trust(address)` for Fastify; `refresh()` re-resolves the names; `stop()` ends the timer. */
export function trustedProxies (entries, { lookup = dns.promises.lookup, refreshMs = 60_000, log = () => {} } = {}) {
  const fixed = new net.BlockList();
  const names = [];
  for (const raw of entries) {
    const e = raw.trim();
    if (!e) continue;
    const [ip, bits] = e.split('/');
    const type = net.isIPv6(ip) ? 'ipv6' : 'ipv4';
    if (net.isIP(ip) && bits !== undefined) fixed.addSubnet(ip, Number(bits), type);
    else if (net.isIP(ip)) fixed.addAddress(ip, type);
    else names.push(e);
  }
  let resolved = new Set();
  const refresh = async () => {
    const next = new Set();
    for (const name of names) {
      try {
        for (const { address } of await lookup(name, { all: true })) next.add(bare(address));
      } catch (e) {
        log(`trusted proxy ${name}: ${e.code || e.message}`);
      }
    }
    resolved = next;
    return [...next];
  };
  const timer = names.length && refreshMs ? setInterval(() => { refresh(); }, refreshMs) : null;
  timer?.unref();
  const ready = names.length ? refresh() : Promise.resolve([]);
  const trust = (address) => {
    const a = bare(address);
    if (!net.isIP(a)) return false;
    return fixed.check(a, net.isIPv6(a) ? 'ipv6' : 'ipv4') || resolved.has(a);
  };
  return { trust, refresh, ready, stop: () => timer && clearInterval(timer) };
}
