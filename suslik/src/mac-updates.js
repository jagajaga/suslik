// SPDX-License-Identifier: AGPL-3.0-only

// Sparkle 2 updates for the macOS app: CI uploads a signed zip, the gateway keeps the newest few and
// regenerates the appcast that Sparkle in the app polls. Public reads (the zip holds no secrets; Sparkle
// trusts it only when its EdDSA signature matches the public key in the app's Info.plist).
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { pipeline } from 'node:stream/promises';
import { AuthError } from './auth.js';
import { parseRange } from './files.js';
import { recordAppNotes, parseNotes } from './updates.js';

export const MAC_KEEP = 5;
const ZIP_NAME = /^Suslik-[\w.]+\.zip$/;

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

export function registerMacUpdates (app, { config, publishAllowed, log = null }) {
  const dir = path.join(config.appDir, 'mac');
  const file = (name) => path.join(dir, name);
  const readBuilds = () => {
    try { return JSON.parse(fs.readFileSync(file('builds.json'), 'utf8')); } catch { return []; }
  };
  const writeAtomic = (name, data) => {
    fs.writeFileSync(file(`.${name}.tmp`), data, { mode: 0o644 });
    fs.renameSync(file(`.${name}.tmp`), file(name));
  };
  let queue = Promise.resolve(); // one publish at a time: each rewrites the build list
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

  // CI: POST ?version=<short>&build=<n>&edSignature=<sign_update>&length=<bytes>[&minimumSystemVersion=26.0], raw zip body.
  app.post('/api/v1/app/publish-mac', async (req, reply) => {
    if (!publishAllowed(req)) throw new AuthError(401, 'Not allowed');
    const q = req.query;
    const version = String(q.version || '');
    const build = Number(q.build);
    const length = Number(q.length);
    const edSignature = String(q.edSignature || '');
    const minimumSystemVersion = String(q.minimumSystemVersion || '26.0');
    if (!/^[\w.]{1,40}$/.test(version) || !Number.isSafeInteger(build) || build <= 0 || !Number.isSafeInteger(length) || length <= 0
      || !/^[A-Za-z0-9+/]{40,200}={0,2}$/.test(edSignature) || !/^\d+(\.\d+){0,2}$/.test(minimumSystemVersion)) {
      throw new AuthError(400, 'version, build, length and edSignature are required');
    }
    if (typeof req.body?.pipe !== 'function') throw new AuthError(400, 'Send the zip as application/zip');
    fs.mkdirSync(dir, { recursive: true });
    const tmp = file(`.upload-${process.pid}-${Date.now()}.zip`);
    const hash = crypto.createHash('sha256');
    let size = 0;
    req.body.on('data', (c) => { hash.update(c); size += c.length; });
    try {
      await pipeline(req.body, fs.createWriteStream(tmp, { mode: 0o644 }));
      const head = Buffer.alloc(2);
      const fd = fs.openSync(tmp, 'r');
      fs.readSync(fd, head, 0, 2, 0);
      fs.closeSync(fd);
      if (head.toString() !== 'PK') throw new AuthError(400, 'Not a zip');
      // The signature covers exactly these bytes; a truncated upload would only fail later, inside the app.
      if (size !== length) throw new AuthError(400, `length says ${length} bytes, received ${size}`);
    } catch (e) {
      fs.rmSync(tmp, { force: true });
      throw e;
    }
    const entry = {
      version, build, file: `Suslik-${version}_${build}.zip`, length, edSignature, minimumSystemVersion,
      sha256: hash.digest('hex'), pubDate: new Date().toUTCString(),
    };
    const run = queue.then(() => {
      // Zip first, then the appcast that points at it: Sparkle never sees a build without its file.
      fs.renameSync(tmp, file(entry.file));
      const builds = [entry, ...readBuilds().filter((b) => b.build !== build)].sort((a, b) => b.build - a.build);
      const kept = builds.slice(0, MAC_KEEP);
      writeAtomic('builds.json', JSON.stringify(kept, null, 2));
      writeAtomic('appcast.xml', renderAppcast(kept, config.publicOrigin + config.basePath));
      const keep = new Set(kept.map((b) => b.file));
      for (const name of fs.readdirSync(dir)) if (ZIP_NAME.test(name) && !keep.has(name)) fs.rmSync(file(name), { force: true });
      try {
        recordAppNotes(config.appDir, 'mac', { version, build, notes: parseNotes(q.notes) });
      } catch (e) { log?.(`app notes not kept: ${e.message}`); }
    });
    queue = run.catch(() => {});
    await run;
    reply.code(201);
    return entry;
  });
}
