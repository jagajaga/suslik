// SPDX-License-Identifier: AGPL-3.0-only

// Can Suslik sign in to this MCP server at all? Asked before the owner is (approvals.js): some services take only the apps
// they know, and say so only when an app registers. This does what OpenClaw does right after his Approve, one step earlier.
// → { ok: true } he may be asked · { ok: false, why } a new app cannot sign in, a token of his own might do ·
// { ok: false, refused: true, why } the service turned Suslik away · null could not tell (then he is asked as before).
import { lookup } from 'node:dns/promises';
import net from 'node:net';

const REDIRECT = 'http://localhost:18789/oauth/mcp/callback';
const LIMIT = 64 * 1024;

const blocked = new net.BlockList();
for (const [a, n, v] of [['0.0.0.0', 8, 'ipv4'], ['10.0.0.0', 8, 'ipv4'], ['100.64.0.0', 10, 'ipv4'], ['127.0.0.0', 8, 'ipv4'], ['169.254.0.0', 16, 'ipv4'],
  ['172.16.0.0', 12, 'ipv4'], ['192.168.0.0', 16, 'ipv4'], ['224.0.0.0', 3, 'ipv4'], ['::', 127, 'ipv6'], ['fc00::', 7, 'ipv6'], ['fe80::', 10, 'ipv6']]) blocked.addSubnet(a, n, v);

/** Only public https addresses: this runs inside the stack's network. */
export async function publicHttps (url, resolve = lookup) {
  let u;
  try { u = new URL(url); } catch { return null; }
  if (u.protocol !== 'https:' || u.username || u.password) return null;
  const found = await resolve(u.hostname.replace(/^\[|\]$/g, ''), { all: true }).catch(() => []);
  return found.length && found.every((a) => !/^::ffff:/i.test(a.address) && !blocked.check(a.address, a.family === 6 ? 'ipv6' : 'ipv4')) ? u : null;
}

export class McpCheck {
  constructor ({ fetch: f = fetch, resolve = lookup, timeoutMs = 10_000 } = {}) {
    Object.assign(this, { fetch: f, resolve, timeoutMs });
  }

  async call (url, body) {
    const u = await publicHttps(url, this.resolve);
    if (!u) return null;
    const r = await this.fetch(u, { method: body ? 'POST' : 'GET', redirect: 'manual', signal: AbortSignal.timeout(this.timeoutMs),
      headers: { accept: 'application/json, text/event-stream', ...(body ? { 'content-type': 'application/json' } : {}) }, body: body && JSON.stringify(body) });
    const text = r.headers.get('content-type')?.includes('json') ? (await r.text()).slice(0, LIMIT) : (await r.body?.cancel(), '');
    let json = null;
    try { json = JSON.parse(text); } catch { /* not JSON */ }
    return { status: r.status, auth: r.headers.get('www-authenticate') || '', json };
  }

  async check (url) {
    try {
      const first = await this.call(url, { jsonrpc: '2.0', id: 1, method: 'initialize',
        params: { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'suslik', version: '1' } } });
      if (!first) return null;
      if (first.status !== 401) return first.status < 300 ? { ok: true } : null;
      const at = new URL(url);
      const about = await this.call(/resource_metadata="([^"]+)"/.exec(first.auth)?.[1] ?? `${at.origin}/.well-known/oauth-protected-resource${at.pathname}`);
      const issuer = new URL(about?.json?.authorization_servers?.[0] ?? at.origin);
      const path = issuer.pathname === '/' ? '' : issuer.pathname;
      const server = (await this.call(`${issuer.origin}/.well-known/oauth-authorization-server${path}`))?.json;
      if (!server) return null;
      if (server.client_id_metadata_document_supported) return { ok: true };
      if (!server.registration_endpoint) return { ok: false, why: 'the service has no way for a new app to sign in' };
      const made = await this.call(server.registration_endpoint, { client_name: 'Suslik', redirect_uris: [REDIRECT], grant_types: ['authorization_code', 'refresh_token'],
        response_types: ['code'], token_endpoint_auth_method: 'none' });
      if (!made) return null;
      if (made.json?.client_id) return { ok: true };
      // A refusal in OAuth's own form is an answer about this app. A wall in front of the service, too many requests or a
      // complaint about a field is not.
      const said = made.json?.error;
      if (said && (made.status === 401 || made.status === 403)) {
        return { ok: false, refused: true, why: String(made.json?.error_description || 'the service refuses apps it does not know').replace(/\s+/g, ' ').slice(0, 200) };
      }
      return null;
    } catch { return null; }
  }
}
