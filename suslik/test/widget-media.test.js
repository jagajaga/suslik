// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { Auth } from '../src/auth.js';
import { loadConfig } from './test-config.js';
import { Widgets } from '../src/widgets.js';
import { WidgetMedia } from '../src/widget-media.js';
import { ConnectError } from '../src/connect.js';
import { buildServer } from '../src/server.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const PHOTO = 'drive:home/photo-0000001';
const VIDEO = 'drive:home/video-0000001';
const FILES = { 'photo-0000001': 'image/heif 900', 'video-0000001': 'video/mp4 11', 'large-0000001': `video/mp4 ${65 * 2 ** 20}`, 'other-0000001': 'video/webm 5' };

function setup (t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'widget-media-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const db = openDb(':memory:');
  const store = new Store(db);
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_DATA_DIR: dir });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const widgets = new Widgets({ store, bridge, config, fallbackMs: 5 });
  const asked = [];
  const client = {
    async stream (p, { id, size }) {
      asked.push(`${id}@${size}`);
      if (!FILES[id]) throw new ConnectError(400, 'connector_error', 'no such file');
      const body = size ? `jpeg-${id}-${size}` : 'video-bytes';
      return new Response(body, { headers: { 'content-type': size ? 'image/jpeg' : 'video/mp4', 'content-length': String(body.length), 'x-original': size ? FILES[id] : '' } });
    },
  };
  widgets.media = new WidgetMedia({ widgets, client, dir: path.join(dir, 'files') });
  const chat = store.createChat({ sessionKey: 'agent:main:stories', title: 'Stories' });
  const make = (widget, toolCallId = 'call-1') => widgets.createWithMedia({ sessionKey: store.chatById(chat.id).session_key, toolCallId, widget: { title: 'Top', html: '<p>x</p>', ...widget } });
  return { dir, db, store, config, bridge, widgets, asked, chat, make };
}

test("a widget's Drive photos are in its page and its gallery is ready before anyone taps", async (t) => {
  const { db, store, config, bridge, widgets, asked, chat, make } = setup(t);
  const made = await make({ html: `<img src="${PHOTO}"><script>const v = "${VIDEO}"</script>`, media: [{ type: 'image', url: VIDEO, caption: 'One' }, { type: 'image', url: PHOTO }] });
  const row = widgets.row(made.id);
  assert.ok(!row.html.includes('drive:'), 'the page needs no network');
  assert.ok(row.html.includes(`data:image/jpeg;base64,${Buffer.from('jpeg-photo-0000001-320').toString('base64')}`));
  const media = JSON.parse(row.media);
  assert.equal(media[0].type, 'video', 'what the file is, not what the bot said');
  assert.equal(media[0].caption, 'One');
  await widgets.media.warming;
  asked.length = 0;

  const auth = new Auth({ db, config });
  const app = buildServer({ config, auth, bridge, store });
  t.after(() => app.close());
  const get = (url, headers = {}) => app.inject({ url: url.slice((config.publicOrigin + config.basePath).length), headers });
  const video = await get(media[0].url);
  assert.equal(video.statusCode, 200);
  assert.equal(video.headers['content-type'], 'video/mp4');
  assert.equal(video.body, 'video-bytes');
  assert.equal((await get(media[0].preview)).body, 'jpeg-video-0000001-480');
  assert.equal((await get(media[1].url)).body, 'jpeg-photo-0000001-2048');
  const part = await get(media[0].url, { range: 'bytes=6-' });
  assert.equal(part.statusCode, 206);
  assert.equal(part.body, 'bytes');
  assert.deepEqual(asked, [], 'all of it was here already');

  assert.equal((await get(media[0].url.replace(/\/0$/, '/7'))).statusCode, 404);
  assert.equal((await get(media[0].url.replace(/[^/]+\/0$/, 'nope/0'))).statusCode, 404);
  fs.rmSync(widgets.media.dir, { recursive: true });
  assert.equal((await get(media[0].url)).body, 'video-bytes', 'fetched again when it was tidied away');
  await new Promise((r) => setTimeout(r, 20));
  store.db.prepare('UPDATE messages SET hidden = 1 WHERE chat_id = ?').run(chat.id);
  assert.equal((await get(media[0].url)).statusCode, 404, 'gone with its message');
});

test('what the phone could not open is refused while the bot can still fix it, and nothing is left behind', async (t) => {
  const { widgets, make } = setup(t);
  await assert.rejects(make({ media: [{ type: 'video', url: 'drive:home/large-0000001' }] }), /media 1 is 65 MB/);
  await assert.rejects(make({ media: [{ type: 'video', url: 'drive:home/other-0000001' }] }), /video\/webm/);
  await assert.rejects(make({ html: '<img src="drive:home/gone-00000001">' }), /could not read drive:home\/gone-00000001/);
  await assert.rejects(make({ title: '', media: [{ type: 'image', url: PHOTO }] }), /title is required/);
  assert.equal(widgets.db.prepare('SELECT count(*) AS n FROM widget_media').get().n, 0);
  assert.deepEqual(fs.existsSync(widgets.media.dir) ? fs.readdirSync(widgets.media.dir) : [], []);
});

test('the same tool call makes one widget, and old files make room', async (t) => {
  const { widgets, make } = setup(t);
  const one = await make({ media: [{ type: 'image', url: PHOTO }] });
  const again = await make({ media: [{ type: 'image', url: PHOTO }] });
  assert.equal(again.id, one.id);
  assert.equal(widgets.db.prepare('SELECT count(*) AS n FROM widget_media').get().n, 1);
  await widgets.media.warming;
  widgets.media.keepBytes = 0;
  widgets.media.tidy();
  assert.deepEqual(fs.readdirSync(widgets.media.dir), []);
});
