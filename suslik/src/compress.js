// SPDX-License-Identifier: AGPL-3.0-only

// JSON answers compressed per Accept-Encoding (brotli, else gzip). Neither Caddy in front compresses this path
// (deploy/Caddyfile.snippet, the public Caddy's site block), so nothing is encoded twice. The Graphs circles
// answer (GET /api/v1/graphs/network?limit=250) is ~300 KB as JSON and ~10x smaller encoded.
// Only whole JSON bodies are touched: streams (files, APK/zip downloads, audio, proxied media), HTML, XML, images,
// HEAD, partial answers and WebSocket upgrades go out as they are.
import { promisify } from 'node:util';
import zlib from 'node:zlib';

const brotli = promisify(zlib.brotliCompress);
const gzip = promisify(zlib.gzip);

export const MIN_BYTES = 1024;
const JSON_TYPE = /^application\/json\s*(;|$)/i;

/**
 * The encoding to answer with for an Accept-Encoding header: 'br', 'gzip' or null (identity).
 * Only codings the client names count (`q=0` refuses one); `*` stands for gzip, never brotli, so a client has to ask
 * for brotli by name. On a tie brotli wins.
 */
export function chooseEncoding (header) {
  if (!header) return null;
  const q = new Map();
  for (const part of String(header).split(',')) {
    const [name, ...params] = part.trim().toLowerCase().split(';');
    if (!name) continue;
    let weight = 1;
    for (const p of params) {
      const m = /^\s*q\s*=\s*([0-9.]+)\s*$/.exec(p);
      if (m) weight = Number(m[1]);
    }
    if (!Number.isFinite(weight)) weight = 0;
    q.set(name.trim(), weight);
  }
  const br = q.get('br') ?? 0;
  const gz = q.get('gzip') ?? q.get('x-gzip') ?? q.get('*') ?? 0;
  if (br > 0 && br >= gz) return 'br';
  if (gz > 0) return 'gzip';
  return null;
}

/** Adds the onSend hook to `app` (before any routes or plugins, so every route of the instance gets it). */
export function registerCompression (app, { minBytes = MIN_BYTES, brotliQuality = 5 } = {}) {
  app.addHook('onSend', async (req, reply, payload) => {
    if (req.method === 'HEAD') return payload;
    if (typeof payload !== 'string' && !Buffer.isBuffer(payload)) return payload; // streams, empty bodies
    const status = reply.statusCode;
    if (status < 200 || status === 204 || status === 206 || status === 304) return payload;
    if (reply.getHeader('content-encoding') || reply.getHeader('content-range')) return payload;
    if (!JSON_TYPE.test(String(reply.getHeader('content-type') || ''))) return payload;
    // The answer depends on Accept-Encoding from here on, whether or not this one is encoded.
    const vary = String(reply.getHeader('vary') || '');
    if (!/(^|,)\s*(accept-encoding|\*)\s*(,|$)/i.test(vary)) reply.header('vary', vary ? `${vary}, Accept-Encoding` : 'Accept-Encoding');
    const size = Buffer.byteLength(payload);
    if (size < minBytes) return payload;
    const encoding = chooseEncoding(req.headers['accept-encoding']);
    if (!encoding) return payload;
    const body = encoding === 'br'
      ? await brotli(payload, { params: { [zlib.constants.BROTLI_PARAM_QUALITY]: brotliQuality, [zlib.constants.BROTLI_PARAM_SIZE_HINT]: size, [zlib.constants.BROTLI_PARAM_MODE]: zlib.constants.BROTLI_MODE_TEXT } })
      : await gzip(payload, { level: 6 });
    reply.header('content-encoding', encoding);
    reply.removeHeader('content-length');
    return body;
  });
}
