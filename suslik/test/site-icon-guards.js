// SPDX-License-Identifier: AGPL-3.0-only
// Guards of the site icon fetch (src/site-icon.js). Each takes the module under test, so site-icon-mutants.test.js can
// run it against a copy with one rule broken and see it fail. The internet is one local server: the fetch's own DNS
// lookup runs for every connection, as in https.request, and only what it lets through reaches that server.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import zlib from 'node:zlib';
import sharp from 'sharp';

const PUBLIC = '93.184.216.34';
export const picture = (size = 32, format = 'png') => sharp({ create: { width: size, height: size, channels: 4, background: '#1a7f37' } })[format]().toBuffer();
export const page = (res, html) => { res.setHeader('content-type', 'text/html; charset=utf-8'); res.end(html); };
export const image = (res, bytes, type = 'image/png') => { res.setHeader('content-type', type); res.end(bytes); };

/** `sites`: host → (req, res); `dns`: host → address(es), or a function called at each lookup. */
export async function internet ({ SiteIcons }, sites, { dns = {}, ...options } = {}) {
  const asked = [];
  const seen = [];
  const given = new Set();
  const server = http.createServer((req, res) => {
    seen.push({ url: `https://${req.headers.host}${req.url}`, headers: req.headers });
    res.on('error', () => {});
    const site = sites[req.headers.host];
    if (site) site(req, res); else { res.statusCode = 404; res.end(); }
  });
  await new Promise((go) => server.listen(0, '127.0.0.1', go));
  const resolve = (name, opts, done) => {
    const a = typeof dns[name] === 'function' ? dns[name]() : dns[name] ?? PUBLIC;
    done(null, [a].flat().map((address) => ({ address, family: address.includes(':') ? 6 : 4 })));
  };
  const request = (u, o, onResponse) => {
    asked.push(u.href);
    for (const k of Object.keys(o)) given.add(k);
    const lookup = (name, lo, done) => o.lookup(name, lo, (err, found) => (err ? done(err) : lo.all ? done(null, [{ address: '127.0.0.1', family: 4 }]) : done(null, '127.0.0.1', 4, found)));
    return http.request({ ...o, host: u.hostname, port: server.address().port, path: u.pathname + u.search, lookup, headers: { ...o.headers, host: u.host } }, onResponse);
  };
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'site-icons-'));
  const make = (more = {}) => new SiteIcons({ dir, resolve, request, timeoutMs: 5000, ...options, ...more });
  return {
    icons: make(), make, dir, asked, seen, options: given, paths: () => seen.map((s) => s.url),
    close: async () => { server.closeAllConnections(); await new Promise((go) => server.close(go)); fs.rmSync(dir, { recursive: true, force: true }); },
  };
}

async function online (mod, sites, options, run) {
  const net = await internet(mod, sites, options);
  try { return await run(net); } finally { await net.close(); }
}

const redirect = (to) => (req, res) => { res.statusCode = 302; res.setHeader('location', to); res.end(); };

export const guards = {
  async 'only the name of a public site is asked, never an address, a port or a user' (mod) {
    const png = await picture();
    await online(mod, {}, {}, async (net) => {
      for (const host of ['localhost', 'router', '127.0.0.1', '10.0.0.1', '0x7f.1', '2130706433', '127.1', '[::1]', '::1', 'a.example:8443', 'user@a.example', 'a.example/x', 'a.example?x', 'a.example#x', 'a.ex ample', '%61.example', '', null, undefined, {}, 'a.'.repeat(200)]) {
        assert.equal(await net.icons.get(host), null, String(host));
      }
      assert.deepEqual(net.asked, []);
    });
    await online(mod, { 'xn--e1afmkfd.example': (req, res) => image(res, png) }, {}, async (net) => {
      assert.ok(await net.icons.get(' ПРИМЕР.example. '), 'a name in another script is asked by its ASCII form');
    });
  },

  async 'a name that leads to an inside address is not connected to' (mod) {
    const png = await picture();
    for (const address of ['127.0.0.1', '10.1.2.3', '172.18.0.4', '192.168.1.1', '169.254.169.254', '100.64.0.1', '0.0.0.0', '198.18.0.1', '224.0.0.1', '::1', 'fd00::1', 'fe80::1', '::ffff:10.0.0.1', '64:ff9b::a00:1', '2002:a00:1::', [PUBLIC, '10.1.2.3'], []]) {
      await online(mod, { 'inside.example': (req, res) => image(res, png) }, { dns: { 'inside.example': address } }, async (net) => {
        assert.equal(await net.icons.get('inside.example'), null, String(address));
        assert.deepEqual(net.paths(), [], String(address));
      });
    }
  },

  async 'a name that changes its address between two connections is checked at each' (mod) {
    const png = await picture();
    let n = 0;
    await online(mod, { 'turns.example': (req, res) => (req.url === '/' ? page(res, '<p>hello') : image(res, png)) }, { dns: { 'turns.example': () => (n++ ? '169.254.169.254' : PUBLIC) } }, async (net) => {
      assert.equal(await net.icons.get('turns.example'), null);
      assert.deepEqual(net.paths(), ['https://turns.example/']);
    });
  },

  async 'a redirect is checked like the first address' (mod) {
    const png = await picture();
    for (const to of ['http://b.example/i.png', 'https://b.example:8443/i.png', 'https://127.0.0.1/i.png', 'https://[::1]/i.png', 'https://u:p@b.example/i.png', 'https://inside.example/i.png', 'file:///etc/passwd', 'https://router/i.png', '//']) {
      const all = (req, res) => image(res, png);
      await online(mod, { 'a.example': redirect(to), 'b.example': all, 'b.example:8443': all, 'inside.example': all, router: all, '127.0.0.1': all, '[::1]': all }, { dns: { 'inside.example': '10.0.0.7' } }, async (net) => {
        assert.equal(await net.icons.get('a.example'), null, to);
        assert.deepEqual(net.paths(), ['https://a.example/', 'https://a.example/favicon.ico'], to);
      });
    }
    await online(mod, { 'a.example': redirect('https://www.a.example/x'), 'www.a.example': (req, res) => image(res, png) }, {}, async (net) => {
      assert.ok(await net.icons.get('a.example'), 'to another public site it is followed');
    });
    await online(mod, { 'a.example': redirect('https://a.example/again') }, {}, async (net) => {
      assert.equal(await net.icons.get('a.example'), null);
      assert.ok(net.asked.length <= 10, `a circle ends: ${net.asked.length}`);
    });
  },

  async 'an icon link is checked like the first address' (mod) {
    const png = await picture();
    const all = (req, res) => image(res, png);
    const links = ['http://b.example/1.png', 'https://b.example:8443/2.png', 'https://127.0.0.1/3.png', 'https://inside.example/4.png', 'data:image/png;base64,AAAA'];
    const html = links.map((l) => `<link rel="icon" href="${l}">`).join('');
    assert.deepEqual(mod.iconLinks(html, 'https://a.example/').map((u) => u.href), ['https://inside.example/4.png'], 'only its lookup can tell that this one is inside');
    await online(mod, { 'a.example': (req, res) => (req.url === '/' ? page(res, html) : (res.statusCode = 404, res.end())), 'b.example': all, 'b.example:8443': all, 'inside.example': all, '127.0.0.1': all },
      { dns: { 'inside.example': '10.0.0.7' } }, async (net) => {
        assert.equal(await net.icons.get('a.example'), null);
        assert.deepEqual(net.paths(), ['https://a.example/', 'https://a.example/favicon.ico']);
      });
  },

  async 'an endless page is read only at its start, a big icon not at all' (mod) {
    const png = await picture();
    let sent = 0;
    const endless = (res) => { const more = () => { while (!res.destroyed && res.write(Buffer.alloc(65536, 32))) sent += 65536; }; res.on('drain', more); more(); };
    await online(mod, { 'a.example': (req, res) => {
      if (req.url === '/i.png') return image(res, png);
      res.setHeader('content-type', 'text/html');
      res.write('<link rel=icon href=/i.png>');
      return endless(res);
    } }, {}, async (net) => {
      assert.ok(await net.icons.get('a.example'));
      assert.ok(sent < 20 * 2 ** 20, `${sent} bytes`);
    });
    const big = Buffer.concat([png, Buffer.alloc(300 * 1024)]);
    await online(mod, { 'a.example': (req, res) => image(res, big) }, {}, async (net) => {
      assert.equal(await net.icons.get('a.example'), null);
    });
  },

  async 'a site that never finishes is given up in time' (mod) {
    await online(mod, { 'a.example': (req, res) => { res.setHeader('content-type', 'text/html'); res.write('<'); } }, { timeoutMs: 300 }, async (net) => {
      const at = performance.now();
      const late = Symbol('late');
      assert.equal(await Promise.race([net.icons.get('a.example'), new Promise((go) => setTimeout(go, 3000, late))]), null);
      assert.ok(performance.now() - at < 2500);
    });
  },

  async 'a site gets no cookie back and learns nothing of who asks' (mod) {
    await online(mod, { 'a.example': (req, res) => { res.setHeader('set-cookie', 'id=1; Path=/'); page(res, '<link rel=icon href=/i.png>'); } }, {}, async (net) => {
      await net.icons.get('a.example');
      assert.equal(net.seen.length, 3);
      for (const { headers } of net.seen) assert.deepEqual(Object.keys(headers).sort(), ['accept', 'accept-encoding', 'connection', 'host', 'user-agent']);
      assert.deepEqual([...net.options].sort(), ['agent', 'headers', 'lookup', 'maxHeaderSize', 'signal'], 'nothing that loosens https (rejectUnauthorized)');
    });
  },

  async 'only a picture by its bytes is taken, whatever the site calls it' (mod) {
    const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><rect width="32" height="32"/></svg>';
    for (const body of ['<html>not a picture at all</html>', svg, `<?xml version="1.0"?>${svg}`, 'GIF89a but nothing else here', Buffer.alloc(0), Buffer.from('89504e470d0a1a0a0000000000000000', 'hex')]) {
      await online(mod, { 'a.example': (req, res) => image(res, body) }, {}, async (net) => {
        assert.equal(await net.icons.get('a.example'), null, String(body).slice(0, 40));
      });
    }
  },

  async 'a picture with too many pixels is not opened' (mod) {
    const bomb = await sharp({ create: { width: 4000, height: 4000, channels: 3, background: '#fff' } }).png({ compressionLevel: 9 }).toBuffer();
    assert.ok(bomb.length < 256 * 1024, 'small enough to be downloaded');
    await online(mod, { 'a.example': (req, res) => image(res, bomb) }, {}, async (net) => {
      assert.equal(await net.icons.get('a.example'), null);
    });
  },

  async 'a packed answer is not unpacked' (mod) {
    const png = await picture();
    await online(mod, { 'a.example': (req, res) => { res.setHeader('content-encoding', 'gzip'); image(res, zlib.gzipSync(png)); }, 'b.example': (req, res) => { res.setHeader('content-encoding', 'gzip'); image(res, png); } }, {}, async (net) => {
      assert.equal(await net.icons.get('a.example'), null);
      assert.equal(await net.icons.get('b.example'), null);
    });
  },

  async 'nothing of the site\'s file leaves but its pixels' (mod) {
    const note = 'a note hidden in the file';
    const jpeg = await sharp({ create: { width: 200, height: 100, channels: 3, background: '#123456' } }).withExif({ IFD0: { ImageDescription: note } }).jpeg().toBuffer();
    assert.ok(jpeg.includes(note));
    await online(mod, { 'a.example': (req, res) => image(res, Buffer.concat([jpeg, Buffer.from(note)]), 'image/x-anything') }, {}, async (net) => {
      const out = await net.icons.get('a.example');
      const meta = await sharp(out).metadata();
      assert.deepEqual([meta.format, meta.width, meta.height], ['png', 64, 32]);
      assert.equal(meta.exif, undefined);
      assert.ok(!out.includes(note));
    });
  },

  async 'a host is asked once however many want it, and four sites at a time' (mod) {
    const png = await picture();
    let now = 0;
    let most = 0;
    const slow = (req, res) => { most = Math.max(most, ++now); setTimeout(() => { now--; image(res, png); }, 30); };
    const hosts = Array.from({ length: 12 }, (_, i) => `s${i}.example`);
    await online(mod, Object.fromEntries(hosts.map((h) => [h, slow])), {}, async (net) => {
      const got = await Promise.all([...hosts, ...hosts, ...hosts.map((h) => h.toUpperCase())].map((h) => net.icons.get(h)));
      assert.ok(got.every(Boolean));
      assert.equal(net.seen.length, 24, 'the page and the icon of each');
      assert.ok(most <= 4, `${most} at once`);
      assert.equal(net.icons.running, 0);
    });
  },

  async 'what was found is kept, and that nothing was found too' (mod) {
    const png = await picture();
    let now = Date.now();
    let down = false;
    const sites = { 'a.example': (req, res) => { if (down) return res.destroy(); return image(res, png); } };
    await online(mod, sites, { now: () => now }, async (net) => {
      const first = await net.icons.get('a.example');
      assert.equal(await net.icons.get('b.example'), null);
      const asked = net.seen.length;
      const again = net.make(); // after a restart
      assert.deepEqual(await again.get('a.example'), first);
      assert.equal(await again.get('b.example'), null);
      assert.equal(net.seen.length, asked, 'nobody was asked again');
      now += 7 * 3_600_000;
      sites['b.example'] = sites['a.example'];
      assert.ok(await again.get('b.example'), 'a miss is tried again after some hours');
      now += 31 * 86_400_000;
      down = true;
      assert.deepEqual(await again.get('a.example'), first, 'a site that is down keeps its icon');
    });
  },

  async 'the kept icons stay under their size, the oldest go first' (mod) {
    let now = Date.now();
    await online(mod, {}, { now: () => now, keepBytes: 40_960 }, async (net) => {
      for (let i = 0; i < 25; i++) { now += 1000; await net.icons.get(`n${i}.example`); }
      const kept = fs.readdirSync(net.dir);
      assert.ok(kept.length <= 10 && kept.length >= 5, `${kept.length} files of a block each`);
      const asked = net.seen.length;
      await net.icons.get('n24.example');
      assert.equal(net.seen.length, asked, 'the newest is still there');
      await net.icons.get('n0.example');
      assert.ok(net.seen.length > asked, 'the oldest went');
    });
  },
};
