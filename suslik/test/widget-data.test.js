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
import { DATA_LIMITS, dataFiles } from '../src/widget-data.js';
import { ConnectError } from '../src/connect.js';
import { buildServer } from '../src/server.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const PAGE = '<!doctype html><html><body><p id="n"></p><script>n.textContent = JSON.parse(document.getElementById("suslik-data").textContent).stories[0].title</script></body></html>';
const FILE = 'Add-ons/News/top.json';

function setup (t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'widget-data-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const vault = path.join(dir, 'vault');
  fs.mkdirSync(path.join(vault, 'Add-ons', 'News'), { recursive: true });
  const db = openDb(':memory:');
  const store = new Store(db);
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_DATA_DIR: dir, SUSLIK_VAULT_DIR: vault });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const widgets = new Widgets({ store, bridge, config, fallbackMs: 1 });
  const asked = [];
  const drive = { up: true };
  widgets.media = new WidgetMedia({ widgets, dir: path.join(dir, 'files'), client: { async stream (p, { id, size }) {
    asked.push(id);
    if (!drive.up) throw new ConnectError(502, 'connector_error', 'down');
    return new Response(`jpeg-${id}-${size}`, { headers: { 'content-type': 'image/jpeg', 'x-original': 'image/jpeg 9' } });
  } } });
  const told = [];
  const news = [];
  bridge.on('widget', (m) => told.push(m));
  bridge.on('message', (m) => news.push(m));
  const chat = store.createChat({ sessionKey: 'agent:main:news', title: 'News' });
  let second = 0;
  const write = (data, file = FILE) => {
    const at = path.join(vault, file);
    fs.writeFileSync(at, typeof data === 'string' ? data : JSON.stringify(data));
    fs.utimesSync(at, 1_700_000_000 + ++second, 1_700_000_000 + second);
  };
  const make = async (widget = {}, toolCallId = `call-${++second}`) => {
    const made = await widgets.createWithMedia({ sessionKey: 'agent:main:news', toolCallId, widget: { title: 'Top', html: PAGE, data: { stories: FILE }, ...widget } });
    await new Promise((r) => setTimeout(r, 15));
    return made.id;
  };
  const read = () => store.updateChat(chat.id, { last_read_id: 1000 });
  const shown = (id) => JSON.parse(/<script type="application\/json" id="suslik-data">([\s\S]*?)<\/script>/.exec(widgets.row(id).html)[1]);
  return { dir, vault, db, store, config, bridge, widgets, asked, drive, told, news, chat, write, make, read, shown };
}

test('new data of an add-on shows in the same widget, without a new message', async (t) => {
  const { store, widgets, told, news, chat, write, make, read, shown } = setup(t);
  write([{ title: 'One' }]);
  const id = await make();
  read();
  assert.deepEqual(shown(id), { stories: [{ title: 'One' }] });
  assert.ok(widgets.row(id).html.startsWith('<!doctype html><script type="application/json"'), 'the data is there before the page reads it');
  const before = store.message(chat.id, widgets.row(id).message_id);
  const messages = () => store.db.prepare('SELECT count(*) AS n FROM messages').get().n;
  const count = messages();
  news.length = 0;

  await widgets.refresh();
  assert.deepEqual(told, [], 'nothing changed');

  write([{ title: 'Two' }]);
  await widgets.refresh();
  assert.deepEqual(shown(id), { stories: [{ title: 'Two' }] });
  const after = store.message(chat.id, before.id);
  const widget = JSON.parse(after.widget);
  assert.equal(widget.id, id, 'the same widget: what he saved in it stays');
  assert.notEqual(widget.sha256, JSON.parse(before.widget).sha256);
  assert.equal(widget.sha256, widgets.document(chat.id, id, 1).sha256);
  assert.equal(after.date, before.date);
  assert.equal(messages(), count);
  assert.deepEqual(told.map((m) => [m.id, m.widget.sha256]), [[before.id, widget.sha256]]);
  assert.deepEqual(news, [], 'not a message event: no push, no chat back from the archive');
});

test('the files are read only when they changed', async (t) => {
  const { widgets, write, make, asked } = setup(t);
  write([{ title: 'One', photo: 'drive:home/photo-0000001' }]);
  await make();
  asked.length = 0;
  const open = t.mock.method(fs, 'openSync');
  await widgets.refresh();
  assert.equal(open.mock.callCount(), 0);
  write([{ title: 'One', photo: 'drive:home/photo-0000001' }]);
  await widgets.refresh();
  assert.equal(open.mock.callCount(), 1);
  assert.deepEqual(asked, [], 'written again with the same content: no pictures fetched, nothing told');
  await widgets.refresh();
  assert.equal(open.mock.callCount(), 1);
});

test("the data's Drive photos are pictures in the page, also the new ones", async (t) => {
  const { widgets, db, drive, write, make, shown } = setup(t);
  const picture = (id) => `data:image/jpeg;base64,${Buffer.from(`jpeg-${id}-320`).toString('base64')}`;
  write([{ title: 'One', photo: 'drive:home/photo-0000001' }]);
  const id = await make();
  assert.equal(shown(id).stories[0].photo, picture('photo-0000001'));
  write([{ title: 'Two', photo: 'drive:home/photo-0000002' }]);
  await widgets.refresh();
  assert.equal(shown(id).stories[0].photo, picture('photo-0000002'));
  assert.equal(db.prepare('SELECT count(*) AS n FROM widget_media WHERE widget_id IS NULL').get().n, 0);

  drive.up = false;
  write([{ title: 'Three', photo: 'drive:home/photo-0000003' }]);
  await widgets.refresh();
  assert.equal(shown(id).stories[0].title, 'Two', 'as it was when a picture does not come');
  drive.up = true;
  await widgets.refresh();
  assert.equal(shown(id).stories[0].title, 'Two', 'not asked again at once');
  widgets.failed.get(id).until = 0;
  await widgets.refresh();
  assert.equal(shown(id).stories[0].title, 'Three');
});

test('data that is broken, missing or too large leaves the widget as it was', async (t) => {
  const { vault, widgets, write, make, read, shown, told } = setup(t);
  write([{ title: 'One' }]);
  const id = await make();
  read();
  const stays = async (why) => {
    const sha = widgets.row(id).sha256;
    await widgets.refresh();
    assert.equal(widgets.row(id).sha256, sha, why);
    assert.deepEqual(shown(id), { stories: [{ title: 'One' }] }, why);
  };
  write('[{"title": "cut of');
  await stays('broken');
  fs.rmSync(path.join(vault, FILE));
  await stays('missing');
  write(JSON.stringify('x'.repeat(DATA_LIMITS.bytes)));
  await stays('too large');
  fs.rmSync(path.join(vault, FILE));
  fs.writeFileSync(path.join(vault, 'secret.json'), '["secret"]');
  fs.symlinkSync(path.join(vault, 'secret.json'), path.join(vault, FILE));
  await stays('a link');
  assert.deepEqual(told, []);
  fs.rmSync(path.join(vault, FILE));
  write([{ title: 'Two' }]);
  await widgets.refresh();
  assert.deepEqual(shown(id), { stories: [{ title: 'Two' }] }, 'good again');
});

test('only an add-on\'s .json files can be named', async (t) => {
  const { dir, vault, make, write } = setup(t);
  for (const file of ['Notes/a.json', 'add-ons/News/top.json', '/vault/Add-ons/News/top.json', 'Add-ons/../secret.json', 'Add-ons/News/../../secret.json', 'Add-ons//top.json',
    'Add-ons/./top.json', 'Add-ons/.hidden/top.json', 'Add-ons/News/.top.json', 'Add-ons\\..\\secret.json', 'Add-ons/News/top.md', 'Add-ons/News/top.json\0', 'Add-ons-2/top.json', 'Add-ons', '', 7, null]) {
    assert.throws(() => dataFiles({ stories: file }), /must be a \.json file an add-on wrote/, String(file));
  }
  assert.throws(() => dataFiles(FILE), /must be an object/);
  assert.throws(() => dataFiles({ 'a"b': FILE }), /A name in data/);
  assert.throws(() => dataFiles(Object.fromEntries([1, 2, 3, 4, 5, 6].map((n) => [`f${n}`, FILE]))), /6 files/);
  assert.equal(dataFiles(undefined), null);

  // Outside Add-ons through a link: the file, its folder, or Add-ons itself.
  fs.mkdirSync(path.join(dir, 'outside', 'News'), { recursive: true });
  fs.writeFileSync(path.join(dir, 'outside', 'News', 'top.json'), '["secret"]');
  fs.symlinkSync(path.join(dir, 'outside', 'News', 'top.json'), path.join(vault, FILE));
  await assert.rejects(make(), /through a link/);
  fs.rmSync(path.join(vault, 'Add-ons', 'News'), { recursive: true });
  fs.symlinkSync(path.join(dir, 'outside', 'News'), path.join(vault, 'Add-ons', 'News'));
  await assert.rejects(make(), /through a link/);
  fs.rmSync(path.join(vault, 'Add-ons'), { recursive: true });
  fs.symlinkSync(path.join(dir, 'outside'), path.join(vault, 'Add-ons'));
  await assert.rejects(make(), /through a link/);
  fs.rmSync(path.join(vault, 'Add-ons'));
  fs.mkdirSync(path.join(vault, FILE), { recursive: true });
  await assert.rejects(make(), /is not a file/);
  fs.rmdirSync(path.join(vault, FILE));
  await assert.rejects(make(), /not in the vault/);
  write('nope');
  await assert.rejects(make(), /not valid JSON/);
});

test('text in a data file cannot become code or markup of the page, nor be refused for an address in it', async (t) => {
  const { widgets, write, make, shown } = setup(t);
  const evil = [{ title: '</script><script>alert(1)</script><!--<img src=https://example.com/x onerror=alert(2)>', css: 'url(https://example.com/a) @import "//example.com/b"', $: "$& $' $1" }];
  write(evil);
  const id = await make();
  assert.deepEqual(shown(id), { stories: evil });
  const { html } = widgets.row(id);
  assert.equal(html.match(/<script/g).length, 2, "the data's and the page's own");
  assert.equal(html.match(/<!--|<img/g), null);
});

test('an unread chat, a deleted message or a chat at work is left alone, and only the owner has add-ons', async (t) => {
  const { store, bridge, widgets, chat, told, write, make, read, shown } = setup(t);
  write([{ title: 'One' }]);
  const id = await make();
  store.updateChat(chat.id, { last_read_id: 0 });
  write([{ title: 'Two' }]);
  await widgets.refresh();
  assert.equal(shown(id).stories[0].title, 'Two');
  assert.deepEqual(told, [], 'an unread message told again would be announced again');

  read();
  const last = store.addMessage(chat.id, { role: 'assistant', text: 'There it is.' });
  bridge.runs.set('run-1', { chatId: chat.id });
  write([{ title: 'Three' }]);
  await widgets.refresh();
  assert.equal(shown(id).stories[0].title, 'Two', 'not while the bot is answering');
  bridge.runs.delete('run-1');
  await widgets.refresh();
  assert.equal(shown(id).stories[0].title, 'Three');
  assert.deepEqual(told.map((m) => m.id), [last.id, widgets.row(id).message_id], 'newest first: Android puts what it does not hold at the end');

  for (let i = 0; i < 20; i++) store.addMessage(chat.id, { role: 'user', text: `${i}` });
  told.length = 0;
  write([{ title: 'Four' }]);
  await widgets.refresh();
  assert.equal(shown(id).stories[0].title, 'Four');
  assert.deepEqual(told, [], 'far up in the chat: shown when he opens it');

  store.q.hideMessage.run(chat.id, widgets.row(id).message_id);
  write([{ title: 'Five' }]);
  await widgets.refresh();
  assert.equal(shown(id).stories[0].title, 'Four', 'deleted: no longer refreshed');

  const other = await make();
  store.db.prepare('UPDATE chats SET deleted = 1 WHERE id = ?').run(chat.id);
  write([{ title: 'Six' }]);
  await widgets.refresh();
  assert.equal(shown(other).stories[0].title, 'Five', 'the chat is deleted');

  store.db.prepare('UPDATE chats SET deleted = 0, user_id = 2 WHERE id = ?').run(chat.id);
  await assert.rejects(make(), (e) => e.status === 403);
});

test('the Telegram link shows the new data, and a widget without data is as before', async (t) => {
  const { db, store, config, bridge, widgets, write, make } = setup(t);
  write([{ title: 'One' }]);
  const id = await make();
  const app = buildServer({ config, auth: new Auth({ db, config }), bridge, store });
  t.after(() => app.close());
  write([{ title: 'Two' }]);
  await widgets.refresh();
  const { link_token: token } = widgets.row(id);
  const page = await app.inject({ url: `/widget/${id}/${token}` });
  assert.equal(page.statusCode, 200);
  assert.match(page.body, /"title":"Two"/);
  const plain = widgets.row(await make({ data: undefined }));
  assert.equal(plain.html, PAGE);
  assert.equal(plain.data, null);
  assert.equal(plain.page, null);
});
