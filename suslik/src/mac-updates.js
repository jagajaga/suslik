// SPDX-License-Identifier: AGPL-3.0-only

// Sparkle 2 updates for the macOS app: the server takes the signed zips from the app's GitHub releases
// (app-releases.js), keeps the newest few and writes the appcast that Sparkle in the app polls. Public reads (the zip
// holds no secrets; Sparkle trusts it only when its EdDSA signature matches the public key in the app's Info.plist).
import fs from 'node:fs';
import path from 'node:path';
import { parseRange } from './files.js';

export const MAC_KEEP = 5;
export const ZIP_NAME = /^Suslik-[\w.]+\.zip$/;

const xml = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&apos;');

/** The appcast for these builds (newest first), with absolute enclosure URLs under `base`. */
export function renderAppcast (builds, base) {
  const items = builds.map((b) => `    <item>
      <title>Version ${xml(b.version)} (${b.build})</title>
      <pubDate>${xml(b.pubDate)}</pubDate>
      <sparkle:version>${b.build}</sparkle:version>
      <sparkle:shortVersionString>${xml(b.version)}</sparkle:shortVersionString>
      <sparkle:minimumSystemVersion>${xml(b.minimumSystemVersion)}</sparkle:minimumSystemVersion>
      <enclosure url="${xml(`${base}/app/mac/${b.file}`)}" length="${b.length}" type="application/octet-stream" sparkle:edSignature="${xml(b.edSignature)}"/>
    </item>`).join('\n');
  return `<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">
  <channel>
    <title>Suslik for Mac</title>
    <link>${xml(`${base}/app/mac/appcast.xml`)}</link>
${items}
  </channel>
</rss>
`;
}

/** A User-Agent cut to what says which app asked ("Suslik/20261124065042 Sparkle/2.10.1"), quoted for a log line. */
export function userAgent (ua) {
  return JSON.stringify(String(ua || '-').replace(/[^\x20-\x7e]/g, '?').slice(0, 120));
}

export function registerMacUpdates (app, { config, log = null }) {
  const dir = path.join(config.appDir, 'mac');
  const file = (name) => path.join(dir, name);
  const readBuilds = () => {
    try { return JSON.parse(fs.readFileSync(file('builds.json'), 'utf8')); } catch { return []; }
  };
  // One line per feed read and zip download (path, status, Sparkle's User-Agent: the app and the build asking; no
  // address): whether installed apps check for updates at all is otherwise invisible, as these requests carry no device.
  if (log) {
    app.addHook('onResponse', async (req, reply) => {
      if (req.method !== 'GET' || !String(req.routeOptions?.url || '').startsWith('/app/mac/')) return;
      const path = (req.url || '').split('?')[0];
      const range = req.headers.range ? ' range' : '';
      log(`mac update GET ${path} status=${reply.statusCode}${range} ua=${userAgent(req.headers['user-agent'])}`);
    });
  }

  app.get('/app/mac/appcast.xml', async (req, reply) => {
    if (!fs.existsSync(file('appcast.xml'))) return reply.code(404).send({ error: 'No Mac release published yet' });
    reply.header('Cache-Control', 'no-store');
    reply.type('application/xml; charset=utf-8');
    return reply.send(fs.readFileSync(file('appcast.xml')));
  });

  // Ranged like the APK, so Sparkle (and anyone else) can resume; ETag is the zip's SHA-256.
  app.get('/app/mac/:name', async (req, reply) => {
    const { name } = req.params;
    if (!ZIP_NAME.test(name) || !fs.existsSync(file(name))) return reply.code(404).send({ error: 'No such build' });
    const p = file(name);
    const size = fs.statSync(p).size;
    const entry = readBuilds().find((b) => b.file === name);
    const etag = entry?.sha256 && entry.length === size ? `"${entry.sha256}"` : null;
    reply.header('Content-Type', 'application/zip');
    reply.header('Content-Disposition', `attachment; filename="${name}"`);
    reply.header('Cache-Control', 'no-store');
    reply.header('Accept-Ranges', 'bytes');
    if (etag) reply.header('ETag', etag);
    const ifRange = req.headers['if-range'];
    const range = ifRange && ifRange !== etag ? null : parseRange(req.headers.range, size);
    if (range === 'unsatisfiable') {
      reply.header('Content-Range', `bytes */${size}`);
      return reply.code(416).send();
    }
    if (range) {
      reply.code(206);
      reply.header('Content-Range', `bytes ${range.start}-${range.end}/${size}`);
      reply.header('Content-Length', range.end - range.start + 1);
      return reply.send(fs.createReadStream(p, { start: range.start, end: range.end }));
    }
    reply.header('Content-Length', size);
    return reply.send(fs.createReadStream(p));
  });
}
