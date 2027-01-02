// SPDX-License-Identifier: AGPL-3.0-only

// The icon of a website named in an answer, for the source pills of the apps (GET /api/v1/site-icon?host=, docs/API.md).
// The apps never ask the site themselves: this does, for all of them, and keeps what it found.
//
// The host comes from text a bot wrote, so the fetch trusts nothing:
// - https on its own port only, a name and never an address, no user or password; the same for every redirect and
//   every icon link (`publicSite`);
// - the connection goes only to addresses that are public, as the connection's own DNS lookup answered them
//   (`publicLookup`), so a name that changes between a check and the connect gains nothing;
// - no cookies, no session, nothing that says who asks; small limits on bytes, hops, tries and time;
// - what comes back is a picture by its first bytes (PNG, JPEG, GIF, WebP, ICO; SVG is not read), decoded with a pixel
//   limit and drawn again as a small PNG. Nothing else of the answer leaves this file.
import { createHash } from 'node:crypto';
import { lookup as dnsLookup } from 'node:dns';
import fs from 'node:fs/promises';
import https from 'node:https';
import { isIP } from 'node:net';
import path from 'node:path';
import sharp from 'sharp';
import { isPublicAddress } from './mcp-check.js';

const SIZE = 64;                       // px: a pill's icon is 16 points, up to 4 pixels each
const PAGE_BYTES = 512 * 1024;         // of the page's start: its icon links are in the head
const ICON_BYTES = 256 * 1024;
const PIXELS = 1024 * 1024;
const HOPS = 4;
const TRIES = 4;                       // icon links tried before /favicon.ico
const SITES_AT_ONCE = 4;
const WAITING_MAX = 200;
const HIT_MS = 30 * 86_400_000;
const MISS_MS = 6 * 3_600_000;
const KEEP_BYTES = 32 * 2 ** 20;
const BLOCK = 4096;                    // what a file costs on disk at least, a miss (an empty file) too

/** `host` as the apps send it → its ASCII name, or null when it is anything but a public site's name. */
export function siteHost (host) {
  const h = String(host ?? '').trim();
  if (!h || h.length > 253 || /[\s/\\:@?#%[\]]/.test(h)) return null;
  return publicSite(`https://${h.replace(/\.$/, '')}/`)?.hostname ?? null;
}

/** The URL when it is https on the default port, to a dotted name that is no address, without a user; else null. */
export function publicSite (url, base) {
  let u;
  try { u = new URL(url, base); } catch { return null; }
  const name = u.hostname.replace(/\.$/, '');
  if (u.protocol !== 'https:' || u.port || u.username || u.password || !name.includes('.') || isIP(name) || name.startsWith('[')) return null;
  return u;
}

/** dns.lookup for the connection itself: an error unless every address of the name is public. */
export function publicLookup (resolve = dnsLookup) {
  return (name, options, done) => resolve(name, { ...options, all: true }, (err, found) => {
    if (err) return done(err);
    if (!found?.length || !found.every((a) => isPublicAddress(a.address, a.family))) return done(new Error('not a public address'));
    return options?.all ? done(null, found) : done(null, found[0].address, found[0].family);
  });
}

/** The picture type by the first bytes, or null. */
export function pictureType (b) {
  if (b.length < 16) return null;
  if (b.readUInt32BE(0) === 0x89504e47) return 'png';
  if (b.readUIntBE(0, 3) === 0xffd8ff) return 'jpeg';
  if (/^GIF8[79]a/.test(b.toString('latin1', 0, 6))) return 'gif';
  if (b.toString('latin1', 0, 4) === 'RIFF' && b.toString('latin1', 8, 12) === 'WEBP') return 'webp';
  return b.readUInt32LE(0) === 0x00010000 && b.readUInt16LE(4) > 0 ? 'ico' : null;
}

/** The page's icon links, best first: the smallest that is big enough, then the biggest. */
export function iconLinks (html, base) {
  const out = [];
  const page = String(html);
  const tag = /<link\s/gi;
  for (let n = 0; n < 200 && tag.exec(page); n++) {
    const end = page.indexOf('>', tag.lastIndex);
    if (end < 0) break;
    if (end - tag.lastIndex > 1000) continue;
    const at = {};
    for (const m of page.slice(tag.lastIndex, end).matchAll(/([a-z-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))/gi)) at[m[1].toLowerCase()] ??= m[2] ?? m[3] ?? m[4];
    const rel = String(at.rel || '').toLowerCase().split(/\s+/);
    const apple = rel.some((r) => r.startsWith('apple-touch-icon'));
    if (!at.href || !(apple || rel.includes('icon'))) continue;
    const url = publicSite(at.href.replace(/&amp;/g, '&').trim(), base);
    if (!url || /svg/i.test(at.type || '') || /\.svg$/i.test(url.pathname)) continue;
    const px = Math.max(0, ...[...String(at.sizes || '').matchAll(/(\d{1,4})x\d/gi)].map((m) => Number(m[1]))) || (apple ? 180 : 32);
    if (!out.some((o) => o.url.href === url.href)) out.push({ url, px });
  }
  return out.sort((a, b) => (b.px >= SIZE) - (a.px >= SIZE) || (a.px >= SIZE ? a.px - b.px : b.px - a.px)).map((o) => o.url);
}

/** The pictures inside an .ico, best first: { png } or { data, width, height } (RGBA). Broken ones are left out. */
export function * icoPictures (b) {
  const entries = [];
  for (let i = 0; i < Math.min(b.readUInt16LE(4), 32) && 6 + 16 * (i + 1) <= b.length; i++) {
    const at = 6 + 16 * i;
    entries.push({ px: b[at] || 256, bits: b.readUInt16LE(at + 6), size: b.readUInt32LE(at + 8), from: b.readUInt32LE(at + 12) });
  }
  entries.sort((x, y) => (y.px >= SIZE) - (x.px >= SIZE) || (x.px >= SIZE ? x.px - y.px : y.px - x.px) || y.bits - x.bits);
  for (const e of entries) {
    const data = b.subarray(e.from, e.from + e.size);
    if (pictureType(data) === 'png') { yield { png: data }; continue; }
    let picture = null;
    try { picture = bitmap(data); } catch { /* cut short, or a kind no icon uses */ }
    if (picture) yield picture;
  }
}

/** An icon's own bitmap (a BMP without its file header, its mask after it) as RGBA. Throws on anything odd. */
function bitmap (b) {
  const head = b.readUInt32LE(0);
  const width = b.readInt32LE(4);
  const height = b.readInt32LE(8) / 2; // the picture and its mask, one above the other
  const bits = b.readUInt16LE(14);
  if (head < 40 || width < 1 || width > 256 || height < 1 || height > 256 || !Number.isInteger(height) || b.readUInt32LE(16) !== 0 || ![1, 4, 8, 24, 32].includes(bits)) throw new Error('not an icon');
  const colours = bits <= 8 ? b.readUInt32LE(32) || 2 ** bits : 0;
  if (colours > 256) throw new Error('not an icon');
  const pixels = head + colours * 4;
  const row = Math.ceil(width * bits / 32) * 4;
  const mask = pixels + row * height;
  const maskRow = Math.ceil(width / 32) * 4;
  const data = Buffer.alloc(width * height * 4);
  let seen = false;
  for (let y = 0; y < height; y++) {
    const line = pixels + row * (height - 1 - y);
    for (let x = 0; x < width; x++) {
      let at = line + x * bits / 8;
      if (bits <= 8) at = head + 4 * ((b.readUInt8(line + Math.floor(x * bits / 8)) >> (8 - bits - (x * bits) % 8)) & (2 ** bits - 1));
      const to = (y * width + x) * 4;
      data[to] = b.readUInt8(at + 2); data[to + 1] = b.readUInt8(at + 1); data[to + 2] = b.readUInt8(at);
      data[to + 3] = bits === 32 ? b.readUInt8(at + 3) : 255;
      seen ||= data[to + 3] > 0;
    }
  }
  // Without an alpha of its own (fewer than 32 bits, or 32 with all of it 0) the mask says what is clear.
  if (bits < 32 || !seen) {
    for (let y = 0; y < height; y++) {
      for (let x = 0; x < width; x++) {
        const at = mask + maskRow * (height - 1 - y) + (x >> 3);
        data[(y * width + x) * 4 + 3] = at < b.length && (b[at] >> (7 - x % 8)) & 1 ? 0 : 255;
      }
    }
  }
  return { data, width, height };
}

/** Downloaded bytes → a PNG of at most 64 × 64, or null when they are no picture. */
export async function smallPng (bytes) {
  const type = pictureType(bytes);
  if (!type) return null;
  for (const p of type === 'ico' ? icoPictures(bytes) : [{ png: bytes }]) {
    try {
      const image = p.png ? sharp(p.png, { limitInputPixels: PIXELS }) : sharp(p.data, { raw: { width: p.width, height: p.height, channels: 4 } });
      const { data, info } = await image.timeout({ seconds: 3 }).resize(SIZE, SIZE, { fit: 'inside', withoutEnlargement: true }).png().toBuffer({ resolveWithObject: true });
      if (info.width >= 8 && info.height >= 8) return data; // smaller is a tracking pixel
    } catch { /* broken: the next one */ }
  }
  return null;
}

export class SiteIcons {
  /** `resolve` is dns.lookup, `request` https.request: tests stand in for the internet with them. */
  constructor ({ dir, resolve = dnsLookup, request = https.request, timeoutMs = 8_000, keepBytes = KEEP_BYTES, now = () => Date.now(), log = () => {} }) {
    Object.assign(this, { dir, request, timeoutMs, keepBytes, now, log });
    this.lookup = publicLookup(resolve);
    this.loading = new Map();
    this.running = 0;
    this.waiting = [];
    this.used = null;
  }

  /** The PNG for a host, or null. Asked for the same host twice at once, the site is asked once. */
  async get (host) {
    const name = siteHost(host);
    if (!name) return null;
    if (!this.loading.has(name)) this.loading.set(name, this.load(name).finally(() => this.loading.delete(name)));
    return this.loading.get(name);
  }

  async load (name) {
    const file = path.join(this.dir, createHash('sha256').update(name).digest('hex').slice(0, 40));
    const kept = await this.read(file);
    if (kept && this.now() - kept.at < (kept.png ? HIT_MS : MISS_MS)) return kept.png;
    if (this.running >= SITES_AT_ONCE) {
      if (this.waiting.length >= WAITING_MAX) return kept?.png ?? null;
      await new Promise((go) => this.waiting.push(go)); // the one that finished hands over its place
    } else this.running++;
    let png = null;
    try {
      png = await this.find(name, AbortSignal.timeout(this.timeoutMs));
    } catch (e) {
      this.log(`site icon: ${e.message}`);
    } finally {
      const next = this.waiting.shift();
      if (next) next(); else this.running--;
    }
    png ??= kept?.png ?? null; // a site that is down keeps the icon it had
    await this.write(file, png).catch((e) => this.log(`site icon: not kept: ${e.message}`));
    return png;
  }

  async find (name, signal) {
    const home = new URL(`https://${name}/`);
    const page = await this.fetch(home, { accept: 'text/html', max: PAGE_BYTES, cut: true, signal });
    const links = page && /^text\/html|^application\/xhtml/i.test(page.type) ? iconLinks(page.bytes.toString('utf8'), page.url) : [];
    const tried = links.slice(0, TRIES);
    for (const url of [...tried, new URL('/favicon.ico', home)]) {
      const got = await this.fetch(url, { accept: 'image/png,image/*;q=0.8', max: ICON_BYTES, signal });
      const png = got && await smallPng(got.bytes);
      if (png) return png;
    }
    return null;
  }

  /** GET with every hop checked → { url, type, bytes }, or null for anything but a whole 200 within `max` (`cut`: its start is enough). */
  async fetch (url, { accept, max, cut = false, signal }) {
    let from;
    for (let hop = 0; hop <= HOPS; hop++) {
      const u = publicSite(url, from);
      if (!u || signal.aborted) return null;
      const r = await this.once(u, { accept, max, cut, signal }).catch(() => null);
      if (!r?.location) return r;
      url = r.location;
      from = u;
    }
    return null;
  }

  once (u, { accept, max, cut, signal }) {
    return new Promise((resolve, reject) => {
      const req = this.request(u, {
        agent: false, lookup: this.lookup, signal, maxHeaderSize: 32 * 1024,
        headers: { accept, 'accept-encoding': 'identity', 'user-agent': 'Mozilla/5.0 (compatible; site-icon)' },
      }, (res) => {
        res.on('error', reject);
        const end = (value) => { resolve(value); req.destroy(); };
        const location = res.headers.location;
        if (res.statusCode >= 300 && res.statusCode < 400 && location) return end({ location });
        // Packed though asked not to: not unpacked, so a small answer cannot grow here.
        if (res.statusCode !== 200 || (res.headers['content-encoding'] || 'identity') !== 'identity') return end(null);
        const chunks = [];
        let size = 0;
        const whole = () => ({ url: u, type: String(res.headers['content-type'] || ''), bytes: Buffer.concat(chunks, Math.min(size, max)) });
        res.on('data', (c) => {
          chunks.push(c);
          size += c.length;
          if (size > max) end(cut ? whole() : null);
        });
        res.on('end', () => resolve(res.complete ? whole() : null));
        return undefined;
      });
      req.on('error', reject);
      req.end();
    });
  }

  /** What is kept for a file name: { png (null for a miss), at }, or null. */
  async read (file) {
    try {
      const { mtimeMs } = await fs.stat(file);
      const png = await fs.readFile(file);
      return { png: png.length ? png : null, at: mtimeMs };
    } catch { return null; }
  }

  async write (file, png) {
    await fs.mkdir(this.dir, { recursive: true });
    const part = `${file}.part`;
    await fs.writeFile(part, png ?? '');
    const at = this.now() / 1000;
    await fs.utimes(part, at, at);
    await fs.rename(part, file);
    this.used = this.used === null ? Infinity : this.used + Math.max(BLOCK, png?.length ?? 0); // counted on the first write
    if (this.used > this.keepBytes) await (this.tidying ??= this.tidy().finally(() => { this.tidying = null; }));
  }

  /** The oldest go until a fifth of the room is free again. */
  async tidy () {
    const files = [];
    for (const f of await fs.readdir(this.dir)) {
      const s = await fs.stat(path.join(this.dir, f)).catch(() => null);
      if (s) files.push({ f, at: s.mtimeMs, size: Math.max(BLOCK, s.size) });
    }
    this.used = files.reduce((n, f) => n + f.size, 0);
    if (this.used <= this.keepBytes) return;
    for (const f of files.sort((a, b) => a.at - b.at)) {
      if (this.used <= this.keepBytes * 0.8) break;
      await fs.rm(path.join(this.dir, f.f), { force: true });
      this.used -= f.size;
    }
  }
}
