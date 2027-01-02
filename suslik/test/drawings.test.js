// SPDX-License-Identifier: AGPL-3.0-only
// Who is told how to draw in an answer: the plugin, the gateway's bot listener and the skill together. Each rule also runs
// against a source with that rule taken out, where it must fail.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { openDb, Store } from '../src/db.js';
import { buildBotServer } from '../src/server.js';
import { loadConfig } from './test-config.js';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SRC = path.join(PKG, 'src', 'drawings.js');
const PLUGIN = path.join(PKG, 'openclaw-plugin', 'suslik-cards', 'index.js');
const SKILL = path.join(PKG, '..', 'openclaw', 'skills', 'rich-answers', 'SKILL.md');
const APP = 'agent:main:dashboard:0a1b';
const TOPIC = 'agent:main:main:thread:100:7';
const MAIN = 'agent:main:main';
const HEAD = /^# Drawing inside an answer\n/;

/** The plugin as it lies in OpenClaw's home, beside the skills. */
async function loadPlugin (t, source, port, { skill = true } = {}) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-drawings-'));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const dir = path.join(home, 'extensions', 'suslik-cards');
  const sdk = path.join(dir, 'node_modules', 'openclaw');
  fs.mkdirSync(sdk, { recursive: true });
  fs.writeFileSync(path.join(sdk, 'package.json'), JSON.stringify({ name: 'openclaw', type: 'module', exports: { './plugin-sdk/plugin-entry': './plugin-entry.js' } }));
  fs.writeFileSync(path.join(sdk, 'plugin-entry.js'), 'export const definePluginEntry = (e) => e;\n');
  fs.writeFileSync(path.join(dir, 'index.js'), source);
  fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify({ type: 'module' }));
  fs.writeFileSync(path.join(dir, 'token'), 'tok');
  if (skill) {
    fs.mkdirSync(path.join(home, 'skills', 'rich-answers'), { recursive: true });
    fs.copyFileSync(SKILL, path.join(home, 'skills', 'rich-answers', 'SKILL.md'));
  }
  process.env.SUSLIK_CARDS_URL = `http://127.0.0.1:${port}`;
  process.env.SUSLIK_NOTIFY_TOKEN_FILE = path.join(dir, 'token');
  const entry = (await import(pathToFileURL(path.join(dir, 'index.js')).href)).default;
  let message;
  const tools = [];
  entry.register({
    registerTool () {}, registerInteractiveHandler () {}, registerAgentToolResultMiddleware () {},
    on (name, fn) { if (name === 'before_prompt_build') message = fn; if (name === 'before_tool_call') tools.push(fn); },
  });
  message.tool = async (event, ctx) => { for (const fn of tools) { const r = await fn(event, ctx); if (r) return r; } return undefined; };
  return message;
}

async function setup (t, { drawings = fs.readFileSync(SRC, 'utf8'), plugin = fs.readFileSync(PLUGIN, 'utf8'), enabled = true, mirror = null, known = null, skill = true } = {}) {
  const store = new Store(openDb(':memory:'));
  const chats = {
    app: store.createChat({ sessionKey: APP, title: 'Tea' }),
    topic: store.createChat({ sessionKey: TOPIC, title: 'Both' }),
    main: store.createChat({ sessionKey: MAIN, title: 'Main', origin: 'telegram' }),
    group: store.createChat({ sessionKey: 'agent:main:telegram:group:-100', title: 'A group' }),
    gone: store.createChat({ sessionKey: 'agent:main:dashboard:gone', title: 'Gone' }),
    job: store.createChat({ sessionKey: 'agent:main:cron:daily', title: 'A job' }),
  };
  store.db.prepare('UPDATE chats SET deleted = 1 WHERE id = ?').run(chats.gone.id);
  for (const c of [chats.topic, chats.main]) {
    store.addMessage(c.id, { role: 'user', text: 'from the app', clientId: `app-${c.id}` });
    store.addMessage(c.id, { role: 'user', text: 'from Telegram', runId: `tg-${c.id}` });
  }
  const copy = path.join(os.tmpdir(), `drawings-${process.pid}-${Math.random().toString(36).slice(2)}.mjs`);
  fs.writeFileSync(copy, drawings.replace("'./telegram-mirror.js'", JSON.stringify(pathToFileURL(path.join(PKG, 'src', 'telegram-mirror.js')).href)));
  let Drawings;
  try { ({ Drawings } = await import(pathToFileURL(copy).href)); } finally { fs.rmSync(copy); }
  const app = buildBotServer({ inbox: null, token: 'tok', deliver: async () => {}, known, drawings: new Drawings({ store, bridge: { mirror }, enabled }) });
  await app.listen({ port: 0, host: '127.0.0.1' });
  t.after(() => app.close());
  const message = await loadPlugin(t, plugin, app.server.address().port, { skill });
  const ask = async (sessionKey, runId = 'r') => message({ prompt: 'how does tea brew?', messages: [], currentUserMessage: 'how does tea brew?' }, { sessionKey, runId });
  const send = (params, sessionKey = APP) => message.tool({ toolName: 'message', runId: 'r', params: { action: 'send', ...params } }, { sessionKey, runId: 'r' });
  return { app, chats, ask, send, told: async (...a) => HEAD.test((await ask(...a))?.appendSystemContext || '') };
}

const RULES = {
  async 'a chat of the apps is told, whoever started the turn' (t, o) {
    const s = await setup(t, o);
    assert.equal(await s.told(APP), true);
    assert.equal(await s.told(APP.toUpperCase().replace('AGENT:MAIN:DASHBOARD', 'agent:main:dashboard')), true, 'OpenClaw may change the case of a key');
  },
  async 'off, nobody is told' (t, o) {
    const s = await setup(t, { ...o, enabled: false });
    assert.equal(await s.ask(APP), undefined);
  },
  async 'in a session shared with Telegram only a run an app started is told' (t, o) {
    const s = await setup(t, o);
    for (const [key, chat] of [[TOPIC, s.chats.topic], [MAIN, s.chats.main]]) {
      assert.equal(await s.told(key, `app-${chat.id}`), true, key);
      assert.equal(await s.told(key, `tg-${chat.id}`), false, key);
      assert.equal(await s.told(key, ''), false, key);
    }
  },
  async 'a run the gateway started itself counts as the app\'s' (t, o) {
    const s = await setup(t, { ...o, mirror: { isAppRun: (chatId, runId) => runId === 'made-here' } });
    assert.equal(await s.told(TOPIC, 'made-here'), true);
    assert.equal(await s.told(TOPIC, 'other'), false);
  },
  async 'a group is not told' (t, o) {
    const s = await setup(t, { ...o, mirror: { isAppRun: () => true } });
    assert.equal(await s.told('agent:main:telegram:group:-100'), false);
  },
  async 'a deleted chat is not told' (t, o) { assert.equal(await (await setup(t, o)).told('agent:main:dashboard:gone'), false); },
  async 'a session that is no chat is not told' (t, o) {
    const s = await setup(t, { ...o, mirror: { isAppRun: () => true } });
    for (const key of ['agent:main:suslik:live:1', 'agent:main:subagent:1', '']) assert.equal(await s.told(key), false, key);
  },
  async 'a scheduled job is not told' (t, o) { assert.equal(await (await setup(t, o)).told('agent:main:cron:daily'), false); },
  async 'the text is the skill without its head, before what changes, and the same each turn' (t, o) {
    let n = 0;
    const known = { look: async () => ({ ok: true, cards: [] }), now: async () => ({ ok: true, text: `- day ${++n}`, ids: [] }) };
    const s = await setup(t, { ...o, known });
    const body = fs.readFileSync(SKILL, 'utf8').split('\n---\n').slice(1).join('\n---\n').trim();
    for (const run of ['r1', 'r2']) {
      const text = (await s.ask(APP, run)).appendSystemContext;
      assert.ok(text.startsWith(`${body}\n\n## His life these days`), text.slice(0, 200));
    }
  },
  async 'a message of blocks alone is sent back to be drawn, where the chat is drawn' (t, o) {
    const s = await setup(t, o);
    const presentation = { title: 'Tea', blocks: [{ type: 'chart' }] };
    assert.match((await s.send({ presentation }))?.blockReason || '', /`view` block/);
    assert.equal((await s.send({ presentation, message: ' ' }))?.block, true);
    assert.equal(await s.send({ presentation, message: 'Tea' }), undefined, 'with text it is shown');
    assert.equal(await s.send({ message: 'Tea' }), undefined);
    assert.equal(await s.send({ presentation, target: '-100' }), undefined, 'to another chat');
    assert.equal(await s.send({ presentation }, 'agent:main:telegram:group:-100'), undefined, 'not drawn there');
  },
};

for (const [name, rule] of Object.entries(RULES)) test(name, (t) => rule(t, {}));

const BROKEN = [
  ['a chat of the apps is told, whoever started the turn', 'drawings', "if (chat.origin === 'app' && !TELEGRAM_KEY.test(key)) return true;", ''],
  ['a chat of the apps is told, whoever started the turn', 'drawings', " || this.store.db.prepare('SELECT * FROM chats WHERE lower(session_key) = lower(?)').get(key)", ''],
  ['off, nobody is told', 'drawings', 'this.enabled && ', ''],
  ['in a session shared with Telegram only a run an app started is told', 'drawings', ' && !TELEGRAM_KEY.test(key)', ''],
  ['in a session shared with Telegram only a run an app started is told', 'drawings', "chat.origin === 'app' && ", ''],
  ['a run the gateway started itself counts as the app\'s', 'drawings', 'this.bridge?.mirror ? this.bridge.mirror.isAppRun(chat.id, runId) : ', ''],
  ['a group is not told', 'drawings', ' || SHARED_KEY.test(key)', ''],
  ['a deleted chat is not told', 'drawings', ' || chat.deleted', ''],
  ['a session that is no chat is not told', 'drawings', 'if (!chat || chat.deleted) return false;', 'if (!chat) return true;'],
  ['a scheduled job is not told', 'plugin', ' || scheduled(ctx.sessionKey)) return \'\';', ") return '';"],
  ['the text is the skill without its head, before what changes, and the same each turn', 'plugin', '[draw, told?.appendSystemContext]', '[told?.appendSystemContext, draw]'],
  ['the text is the skill without its head, before what changes, and the same each turn', 'plugin', ".replace(/^---\\n[\\s\\S]*?\\n---\\n/, '')", ''],
  ['a message of blocks alone is sent back to be drawn, where the chat is drawn', 'plugin', 'if (p.target || p.to || p.channel || ', 'if ('],
  ['a message of blocks alone is sent back to be drawn, where the chat is drawn', 'plugin', "if (!await drawing({ ...ctx, runId: event.runId || ctx?.runId })) return undefined;", ''],
];
for (const [name, file, from, to] of BROKEN) {
  test(`broken: ${name} (${from.slice(0, 50)})`, async (t) => {
    const text = fs.readFileSync(file === 'plugin' ? PLUGIN : SRC, 'utf8');
    assert.equal(text.split(from).length, 2, `once in the source: ${from}`);
    await assert.rejects(async () => RULES[name](t, { [file]: text.replace(from, () => to) }), { name: 'AssertionError' });
  });
}

test('without the skill file or the gateway a turn goes on as before', async (t) => {
  assert.equal(await (await setup(t, { skill: false })).ask(APP), undefined);
  const s = await setup(t);
  await s.app.close();
  assert.equal(await s.ask(APP), undefined);
});

test('the switch is off unless it is 1', () => {
  for (const [value, on] of [[undefined, false], ['', false], ['0', false], ['1', true]]) assert.equal(loadConfig({ SUSLIK_DRAWINGS: value }).drawings, on, String(value));
});
