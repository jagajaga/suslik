// SPDX-License-Identifier: AGPL-3.0-only

// The meetings service behind Suslik's auth: /api/v1/meetings/<path> → <SUSLIK_MEETINGS_URL>/<path>.
//
// The app (Suslik's meetings screens and uploader) talks only to the gateway with
// its own device token; the gateway holds the meetings service's UPLOAD_TOKEN and never hands it out.
// Bodies stream through in both directions (audio with Range, tus uploads), and tus Location
// headers are rewritten to the proxy path.

import { Readable } from 'node:stream';
import { VoiceTaskNotes, voiceChange, isTaskRead, VOICE_TASK_MAX_BODY } from './voice-tasks.js';

const PASS_REQUEST = ['accept', 'content-type', 'content-length', 'range', 'if-range', 'if-none-match', 'if-modified-since',
  'tus-resumable', 'upload-length', 'upload-offset', 'upload-metadata', 'upload-defer-length', 'upload-concat', 'x-http-method-override'];
const DROP_RESPONSE = new Set(['connection', 'keep-alive', 'transfer-encoding', 'content-encoding', 'set-cookie', 'www-authenticate']);

/** A change to the people registry made through the proxy (rename, merge, "not a person"…): what the graphs show changed. */
export function peopleChange (method, rest) {
  return !['GET', 'HEAD', 'OPTIONS'].includes(method) && /^\/v1\/people\//.test(rest);
}

/** Registers the proxy in its own scope (raw bodies, no JSON parsing). Owner account only.
 *  claimIdempotencyKey: the signed-in scopes' Idempotency-Key preHandler (idempotency.js).
 *  onPeopleChanged: called after the meetings service accepted a change to the people registry. */
export function registerMeetingsProxy (app, { url, token, basePath = '', requireDevice, claimIdempotencyKey = null, fetchImpl = globalThis.fetch, log = () => {},
  voiceTasks = new VoiceTaskNotes(), onPeopleChanged = () => {} }) {
  const upstream = url.replace(/\/+$/, '');
  const publicPrefix = `${basePath.replace(/\/+$/, '')}/api/v1/meetings`;
  const originOf = (req) => {
    const proto = String(req.headers['x-forwarded-proto'] || req.protocol || 'https').split(',')[0].trim();
    const host = String(req.headers['x-forwarded-host'] || req.headers.host || '').split(',')[0].trim();
    return host ? `${proto}://${host}` : '';
  };

  // The upload speed test page opens in the phone's browser, which has no session: its link carries a short-lived
  // key that the meetings service checks itself, so these two paths go through without the device token (and without
  // the meetings service's token).
  app.register(async (scope) => {
    scope.removeAllContentTypeParsers();
    scope.addContentTypeParser('*', (req, payload, done) => done(null));
    const forward = (hasBody) => async (req, reply) => {
      const k = req.query?.k;
      if (typeof k !== 'string' || !k) return reply.code(403).send({ error: 'No key' });
      const rest = req.url.slice('/api/v1/meetings'.length);
      let res;
      try {
        res = await fetchImpl(upstream + rest, {
          method: req.method,
          headers: hasBody && req.headers['content-type'] ? { 'content-type': req.headers['content-type'] } : {},
          ...(hasBody ? { body: Readable.toWeb(req.raw), duplex: 'half' } : {}),
          redirect: 'manual',
        });
      } catch (e) {
        log(`meetings proxy: ${req.method} speedtest: ${e.message}`);
        return reply.code(502).send({ error: 'The meetings service is not reachable' });
      }
      reply.code(res.status);
      for (const [h, v] of res.headers) if (!DROP_RESPONSE.has(h) && h !== 'content-length') reply.header(h, v);
      const body = await res.text();
      // The page posts to an absolute path of the meetings service; here that path is under the proxy.
      return reply.send(hasBody ? body : body.replace('"/speedtest/up?k="', JSON.stringify(`${publicPrefix}/speedtest/up?k=`)));
    };
    scope.get('/api/v1/meetings/speedtest', forward(false));
    scope.post('/api/v1/meetings/speedtest/up', forward(true));
  });

  app.register(async (scope) => {
    scope.removeAllContentTypeParsers();
    scope.addContentTypeParser('*', (req, payload, done) => done(null)); // leave the body on req.raw
    scope.addHook('preHandler', requireDevice);
    if (claimIdempotencyKey) scope.addHook('preHandler', claimIdempotencyKey); // Idempotency-Key (idempotency.js)
    const handler = async (req, reply) => {
      if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Meetings are only available to the owner' });
      const rest = req.url.slice('/api/v1/meetings'.length) || '/';
      if (!rest.startsWith('/') || rest.startsWith('//') || rest.includes('/../')) return reply.code(400).send({ error: 'Bad path' });
      const headers = { authorization: `Bearer ${token}` };
      for (const h of PASS_REQUEST) if (req.headers[h] != null) headers[h] = req.headers[h];
      const hasBody = !['GET', 'HEAD', 'OPTIONS', 'DELETE'].includes(req.method);
      // A voice change (naming…): its small JSON body is read first, to remember what was asked with the task.
      const change = voiceChange(req.method, rest);
      let askBody = null;
      if (change) {
        askBody = await readSmall(req.raw, VOICE_TASK_MAX_BODY);
        if (askBody == null) return reply.code(413).send({ error: 'Body too large' });
        delete headers['content-length'];
      }
      let res;
      try {
        res = await fetchImpl(upstream + rest, {
          method: req.method,
          headers,
          ...(change ? { body: askBody } : hasBody ? { body: Readable.toWeb(req.raw), duplex: 'half' } : {}),
          redirect: 'manual',
        });
      } catch (e) {
        log(`meetings proxy: ${req.method} ${rest.split('?')[0]}: ${e.message}`);
        return reply.code(502).send({ error: 'The meetings service is not reachable' });
      }
      if (res.ok && peopleChange(req.method, rest)) {
        try { onPeopleChanged(); } catch (e) { log(`meetings proxy: people changed: ${e.message}`); }
      }
      if (rest === '/v1/speedtest/link' && res.ok) {
        // The meetings service builds the link from the address it was called on, which only the gateway can reach.
        const j = await res.json();
        const key = new URL(j.url).searchParams.get('k');
        return reply.send({ ...j, url: `${originOf(req)}${publicPrefix}/speedtest?k=${encodeURIComponent(key)}` });
      }
      const json = String(res.headers.get('content-type') || '').includes('json');
      if (json && ((change && res.status === 202) || (isTaskRead(req.method, rest) && res.ok))) {
        const text = await res.text();
        let body = null;
        try { body = JSON.parse(text); } catch { body = null; }
        reply.code(res.status).header('cache-control', 'no-store').header('content-type', 'application/json; charset=utf-8');
        if (body == null) return reply.send(text);
        if (change) voiceTasks.remember(change, askBody, body);
        return reply.send(voiceTasks.annotate(body));
      }
      reply.code(res.status);
      // tus Location as an absolute URL through the proxy: the meetings service's uploader resolves a relative one against
      // its own base (…/api/v1/meetings), which would double the prefix; an absolute one it uses as is.
      const origin = originOf(req);
      for (const [k, v] of res.headers) {
        if (DROP_RESPONSE.has(k)) continue;
        if (k === 'location' && v.startsWith('/')) reply.header(k, origin + publicPrefix + v);
        else if (k === 'location' && v.startsWith(upstream)) reply.header(k, origin + publicPrefix + v.slice(upstream.length));
        else reply.header(k, v);
      }
      if (req.method === 'HEAD' || !res.body) return reply.send();
      // A whole JSON read (lists, details) goes out as one body, so the gateway's hooks give it an ETag and a 304 on
      // If-None-Match (conditional.js: the meetings service has no validators of its own for JSON) and compress it.
      // A validator or 304 of the meetings service itself (its media files) passes through as it is.
      if (req.method === 'GET' && res.status === 200 && json && !res.headers.get('content-range')) {
        return reply.send(Buffer.from(await res.arrayBuffer()));
      }
      return reply.send(Readable.fromWeb(res.body));
    };
    scope.route({ method: ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'], url: '/api/v1/meetings/*', handler });
  });
}

/** The whole body as a Buffer, or null when it is longer than `max`. */
async function readSmall (stream, max) {
  const chunks = [];
  let n = 0;
  for await (const c of stream) {
    n += c.length;
    if (n > max) return null;
    chunks.push(c);
  }
  return Buffer.concat(chunks);
}
