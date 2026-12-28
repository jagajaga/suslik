// SPDX-License-Identifier: AGPL-3.0-only

// Photos and videos of the owner's Google Drive in a widget (docs/API.md "Widgets"). The bot only names the files,
// `drive:<account>/<file id>`; this takes Google's ready pictures of them before the widget is shown, so it opens with
// its contents, and serves the app's gallery from here. Files are read through the connector, which has no other door
// to Drive than this one.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { Readable, Transform } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { WidgetError } from './widgets.js';

const REF = /drive:([a-z0-9_]{1,40})\/([A-Za-z0-9_-]{10,128})/g;
const ONE = new RegExp(`^${REF.source}$`);
const NAME = /^(\d{1,2})(p?)$/;
const INLINE_MAX = 60;
const MEDIA_MAX = 20;
const PX = { inline: 320, preview: 480, full: 2048 };
const VIDEO_MAX = 64 * 2 ** 20;                 // what the phone's gallery opens
const PICTURE_MAX = 12 * 2 ** 20;
const PLAYS = /^video\/(?:mp4|quicktime|x-m4v)$/;
const KEEP_BYTES = 2 ** 30;

const bad = (msg) => new WidgetError(400, msg);

/** `work` for each item, at most `n` at a time. */
async function each (items, n, work) {
  let next = 0;
  await Promise.all(Array.from({ length: Math.min(n, items.length) }, async () => {
    while (next < items.length) await work(items[next++]);
  }));
}

export class WidgetMedia {
  constructor ({ widgets, client, dir, log = () => {}, keepBytes = KEEP_BYTES }) {
    this.widgets = widgets;
    this.db = widgets.db;
    this.client = client;
    this.dir = dir;
    this.log = log;
    this.keepBytes = keepBytes;
    this.loading = new Map();
    this.db.exec('CREATE TABLE IF NOT EXISTS widget_media (token TEXT PRIMARY KEY, widget_id TEXT, items TEXT NOT NULL, created_at INTEGER NOT NULL)');
  }

  wants (widget) {
    return (typeof widget?.html === 'string' && widget.html.search(REF) >= 0) ||
      (Array.isArray(widget?.media) && widget.media.some((m) => ONE.test(String(m?.url || ''))));
  }

  read (item, size, timeoutMs) {
    return this.client.stream('/v1/media/drive', { account: item.account, id: item.id, size }, { timeoutMs });
  }

  /** The bot's widget with its Drive files as pictures in the page and links of this server. Errors are for the bot. */
  async prepare (widget) {
    const { basePath, publicOrigin } = this.widgets.config;
    const token = crypto.randomBytes(24).toString('base64url');
    const inline = new Map([...String(widget.html || '').matchAll(REF)].map(([ref, account, id]) => [ref, { account, id }]));
    if (inline.size > INLINE_MAX) throw bad(`html names ${inline.size} Drive files; the limit is ${INLINE_MAX}`);
    if (widget.media?.length > MEDIA_MAX) throw bad('Expected at most 20 photos or videos');
    const items = (widget.media || []).map((m, n) => {
      const ref = ONE.exec(String(m?.url || ''));
      return ref ? { n, account: ref[1], id: ref[2] } : null;
    });
    const jobs = [...[...inline.values()].map((item) => ({ item, px: PX.inline })), ...items.filter(Boolean).map((item) => ({ item, px: PX.preview }))];
    try {
      await each(jobs, 24, async ({ item, px }) => {
        const r = await this.read(item, px, 10_000).catch((e) => {
          this.log(`widget media: ${e.message}`);
          throw bad(`The server could not read drive:${item.account}/${item.id}. It must be a photo or video in that account's Google Drive.`);
        });
        const data = Buffer.from(await r.arrayBuffer());
        const [mime = '', bytes = '0'] = String(r.headers.get('x-original') || '').split(' ');
        item.type = r.headers.get('content-type');
        item.video = mime.startsWith('video/');
        if (px === PX.inline) { item.url = `data:${item.type};base64,${data.toString('base64')}`; return; }
        if (item.video && !PLAYS.test(mime)) throw bad(`media ${item.n + 1} is ${mime}: phones play MP4 and QuickTime. Leave it out of media, or show its still in the page.`);
        if (item.video && Number(bytes) > VIDEO_MAX) throw bad(`media ${item.n + 1} is ${Math.ceil(Number(bytes) / 2 ** 20)} MB; the limit for a video is ${VIDEO_MAX / 2 ** 20} MB. Leave it out of media, or show its still in the page.`);
        fs.mkdirSync(path.join(this.dir, token), { recursive: true });
        fs.writeFileSync(path.join(this.dir, token, `${item.n}p`), data);
        item.mime = item.video ? mime : item.type;
      });
    } catch (e) {
      this.drop(token);
      if (e instanceof WidgetError) throw e;
      this.log(`widget media: ${e.message}`);
      throw bad('The Drive files could not be read just now. Call the tool again.');
    }
    const media = widget.media?.map((m, n) => {
      const item = items[n];
      if (!item) return m;
      const url = `${publicOrigin}${basePath}/widget-media/${token}/${n}`;
      return { ...m, type: item.video ? 'video' : 'image', url, preview: `${url}p` };
    });
    this.db.prepare('INSERT INTO widget_media (token, items, created_at) VALUES (?, ?, ?)').run(token,
      JSON.stringify(items.filter(Boolean).map(({ n, account, id, video, mime, type }) => ({ n, account, id, video, mime, type }))), Math.floor(Date.now() / 1000));
    return { token, widget: { ...widget, html: String(widget.html || '').replace(REF, (ref) => inline.get(ref).url), ...(media ? { media } : {}) } };
  }

  /** The widget is made: fetch the full files now, in the order shown, so the first tap opens at once. */
  keep (token, widgetId) {
    this.db.prepare('UPDATE widget_media SET widget_id = ? WHERE token = ?').run(widgetId, token);
    const items = this.items(token);
    this.tidy();
    this.warming = each(items, 4, (item) => this.load(token, item, false).catch((e) => this.log(`widget media: ${e.message}`)));
  }

  drop (token) {
    this.db.prepare('DELETE FROM widget_media WHERE token = ?').run(token);
    fs.rmSync(path.join(this.dir, token), { recursive: true, force: true });
  }

  items (token) {
    const row = this.db.prepare('SELECT items FROM widget_media WHERE token = ?').get(token);
    return row ? JSON.parse(row.items) : [];
  }

  /** One file on disk, fetched once however many ask for it. */
  load (token, item, preview) {
    const to = path.join(this.dir, token, `${item.n}${preview ? 'p' : ''}`);
    if (fs.existsSync(to)) return Promise.resolve(to);
    if (this.loading.has(to)) return this.loading.get(to);
    const work = (async () => {
      const whole = item.video && !preview;
      const r = await this.read(item, whole ? 0 : preview ? PX.preview : PX.full, whole ? 120_000 : 20_000);
      const want = Number(r.headers.get('content-length') || 0);
      const most = whole ? VIDEO_MAX : PICTURE_MAX;
      fs.mkdirSync(path.dirname(to), { recursive: true });
      const part = `${to}.part`;
      let got = 0;
      try {
        await pipeline(Readable.fromWeb(r.body), new Transform({
          transform (chunk, _, done) { got += chunk.length; done(got > most ? new Error('the file is too large') : null, chunk); },
        }), fs.createWriteStream(part));
        if (!got || (want && got !== want)) throw new Error('the file came cut short');
        fs.renameSync(part, to);
      } finally {
        fs.rmSync(part, { force: true });
      }
      return to;
    })().finally(() => this.loading.delete(to));
    this.loading.set(to, work);
    return work;
  }

  /** The app asks for a file of a widget still on screen somewhere: {path, size, mime}, or null. */
  async file (token, name) {
    const m = NAME.exec(String(name || ''));
    const row = m && this.db.prepare('SELECT * FROM widget_media WHERE token = ?').get(String(token || ''));
    if (!row?.widget_id || !this.widgets.live(row.widget_id)) return null;
    const item = JSON.parse(row.items).find((i) => i.n === Number(m[1]));
    if (!item) return null;
    try {
      const p = await this.load(row.token, item, !!m[2]);
      const now = new Date();
      fs.utimesSync(path.dirname(p), now, now);
      return { path: p, size: fs.statSync(p).size, mime: m[2] || !item.video ? item.type : item.mime };
    } catch (e) {
      this.log(`widget media: ${e.message}`);
      return null;
    }
  }

  /** The least recently opened widgets' files go first; they are fetched again when asked for. */
  tidy () {
    let names = [];
    try { names = fs.readdirSync(this.dir); } catch { return; }
    const sets = names.map((name) => {
      const at = path.join(this.dir, name);
      const files = fs.readdirSync(at);
      return { at, used: fs.statSync(at).mtimeMs, bytes: files.reduce((n, f) => n + (fs.statSync(path.join(at, f), { throwIfNoEntry: false })?.size || 0), 0) };
    }).sort((a, b) => b.used - a.used);
    let total = 0;
    for (const s of sets) {
      total += s.bytes;
      if (total > this.keepBytes) fs.rmSync(s.at, { recursive: true, force: true });
    }
  }
}
