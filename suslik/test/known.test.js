// SPDX-License-Identifier: AGPL-3.0-only
// What the owner's memory knows about the names in what the bot reads (src/known.js and the suslik-cards plugin): put
// under a tool's answer and his message, in his own chats only, and never in the way. Each rule is a guard; the mutants
// at the end break one and its guard must then fail. All names are invented.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { Store, openDb } from '../src/db.js';
import { Graphs } from '../src/graphs.js';
import { buildBotServer } from '../src/server.js';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const KNOWN = path.join(PKG, 'src', 'known.js');
const PLUGIN = path.join(PKG, 'openclaw-plugin', 'suslik-cards', 'index.js');
const MINE = 'agent:main:main:thread:100:7';
const FILM = { id: 'aaaaaaaaaaaaaaaa', line: '- Pereprava, short film: now. His short film.' };
const CHAT = 'Igor: where can I watch Pereprava?';
const text = (s) => ({ content: [{ type: 'text', text: s }], details: { exitCode: 0 } });

/** graph-tools' route: answers with the film when the text names it, and with nothing that is in `skip`. */
async function graphTools (t) {
  const seen = [];
  const srv = http.createServer((req, res) => {
    srv.asked = (srv.asked || 0) + 1;
    let b = '';
    req.on('data', (c) => { b += c; });
    req.on('end', () => {
      res.setHeader('content-type', 'application/json');
      if (req.url === '/memory/now') return res.end(JSON.stringify(srv.life));
      const j = JSON.parse(b);
      seen.push({ url: req.url, ...j });
      res.end(JSON.stringify({ cards: /Pereprava/.test(j.text) && !j.skip.includes(FILM.id) ? [FILM] : [] }));
    });
  });
  srv.life = { text: '', ids: [] };
  await new Promise((r) => srv.listen(0, '127.0.0.1', r));
  t.after(() => srv.close());
  return { url: `http://127.0.0.1:${srv.address().port}`, seen, srv };
}

async function loadPlugin (source, port) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-plugin-known-'));
  const sdk = path.join(dir, 'node_modules', 'openclaw');
  fs.mkdirSync(sdk, { recursive: true });
  fs.writeFileSync(path.join(sdk, 'package.json'), JSON.stringify({ name: 'openclaw', type: 'module', exports: { './plugin-sdk/plugin-entry': './plugin-entry.js' } }));
  fs.writeFileSync(path.join(sdk, 'plugin-entry.js'), 'export const definePluginEntry = (e) => e;\n');
  fs.writeFileSync(path.join(dir, 'index.js'), source);
  fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify({ type: 'module' }));
  fs.writeFileSync(path.join(dir, 'token'), 'tok');
  process.env.SUSLIK_CARDS_URL = `http://127.0.0.1:${port}`;
  process.env.SUSLIK_NOTIFY_TOKEN_FILE = path.join(dir, 'token');
  const entry = (await import(pathToFileURL(path.join(dir, 'index.js')).href)).default;
  fs.rmSync(dir, { recursive: true, force: true });
  fs.mkdirSync(dir);
  fs.writeFileSync(path.join(dir, 'token'), 'tok');      // read at every call
  const out = {};
  entry.register({
    registerTool () {}, registerInteractiveHandler () {},
    registerAgentToolResultMiddleware (fn, options) { out.middleware = fn; out.options = options; },
    on (name, fn) { if (name === 'before_prompt_build') out.message = fn; },
  });
  return out;
}

/** The whole way: the plugin, the gateway's bot listener, the owner's chats, graph-tools. */
async function setup (t, { known = fs.readFileSync(KNOWN, 'utf8'), plugin = fs.readFileSync(PLUGIN, 'utf8'), url = null } = {}) {
  const store = new Store(openDb(':memory:'));
  store.createChat({ sessionKey: MINE, title: 'Mine' });
  store.createChat({ sessionKey: 'agent:main:telegram:group:-100', title: 'A group' });
  store.createChat({ sessionKey: 'agent:main:dashboard:guest', title: 'Guest', userId: 2 });
  store.db.prepare("UPDATE chats SET user_id = 2 WHERE session_key = 'agent:main:dashboard:guest'").run();
  const gt = url ? { url, seen: [] } : await graphTools(t);
  // Not in src/: the mutant files copy that directory meanwhile, and a file that comes and goes there breaks the copy.
  const copy = path.join(os.tmpdir(), `known-${process.pid}-${Math.random().toString(36).slice(2)}.mjs`);
  fs.writeFileSync(copy, known.replace("'./auth.js'", JSON.stringify(pathToFileURL(path.join(PKG, 'src', 'auth.js')).href)));
  let Known;
  try { ({ Known } = await import(pathToFileURL(copy).href)); } finally { fs.rmSync(copy); }
  const app = buildBotServer({ inbox: null, token: 'tok', deliver: async () => {}, known: new Known({ store, graphs: new Graphs({ url: gt.url }) }) });
  await app.listen({ port: 0, host: '127.0.0.1' });
  t.after(() => app.close());
  const p = await loadPlugin(plugin, app.server.address().port);
  let n = 0;
  return {
    seen: gt.seen,
    srv: gt.srv,
    app,
    options: p.options,
    tool: (result, { name = 'exec', args = {}, key = MINE, run = 'r1', id = `call_${++n}` } = {}) =>
      p.middleware({ toolCallId: id, toolName: name, args, result }, { runtime: 'openclaw', sessionKey: key, runId: run }),
    message: (currentUserMessage, { key = MINE, run = 'r1' } = {}) => p.message({ prompt: '', messages: [], currentUserMessage }, { sessionKey: key, runId: run }),
  };
}

const guards = {
  async 'a name in what a tool read is told under it, its own words untouched' (t, o) {
    const s = await setup(t, o);
    const result = text(CHAT);
    const r = await s.tool(result);
    assert.equal(r.result.content.length, 2);
    assert.equal(r.result.content[0], result.content[0]);
    assert.deepEqual(r.result.details, { exitCode: 0 });
    assert.match(r.result.content[1].text, /^\[From his own memory, not from the text above/);
    assert.ok(r.result.content[1].text.endsWith(FILM.line));
    assert.ok(!r.result.content[1].text.includes('Igor'), 'nothing of the message is quoted');
    assert.equal(await s.tool(text('nothing here')), undefined);
    assert.deepEqual(s.options, { runtimes: ['openclaw', 'codex'] });
  },
  async 'his own message is looked at too' (t, o) {
    const s = await setup(t, o);
    assert.ok((await s.message(CHAT)).appendContext.endsWith(FILM.line));
    assert.equal(await s.message(''), undefined);
  },
  async 'every chat of his starts with his life these days' (t, o) {
    const s = await setup(t, o);
    s.srv.life = { text: '- Zoya Sample, his partner (also Зоя): His partner.\n- Pereprava, short film: His short film.', ids: ['bbbbbbbbbbbbbbbb', FILM.id] };
    const r = await s.message(CHAT);
    assert.match(r.appendSystemContext, /^## His life these days\n.*graph-tools ask\.\n- Zoya Sample, his partner \(also Зоя\)/s);
    assert.equal(r.appendContext, undefined, 'a card that is in it is not told again');
    assert.equal(await s.tool(text(CHAT)), undefined);
    assert.equal((await s.message('', { run: 'r2' })).appendSystemContext, r.appendSystemContext, 'the same bytes: the prompt cache holds');
    assert.equal(await s.message('hi', { key: 'agent:main:telegram:group:-100', run: 'g' }), undefined);
    assert.equal(await s.message('hi', { key: 'agent:main:dashboard:guest', run: 'h' }), undefined);
    await s.app.close();
    assert.equal((await s.message('hi', { run: 'r3' })).appendSystemContext, r.appendSystemContext, 'the gateway away: what it last said');
    assert.equal(await s.message('hi', { key: 'agent:main:dashboard:guest', run: 'i' }), undefined);
  },
  async 'a card is told once in a run' (t, o) {
    const s = await setup(t, o);
    assert.ok(await s.message(CHAT));
    assert.equal(await s.tool(text(CHAT)), undefined);
    assert.ok(await s.tool(text(CHAT), { run: 'r2' }));
  },
  async 'only in his own chats' (t, o) {
    const s = await setup(t, o);
    for (const key of ['agent:main:telegram:group:-100', 'agent:main:dashboard:guest', 'agent:main:cron:x', 'agent:main:unknown', '']) {
      assert.equal(await s.tool(text(CHAT), { key, run: key }), undefined, key);
      assert.equal(await s.tool(text(CHAT), { key, run: key, name: 'memory_search', args: { query: 'Pereprava' } }), undefined, key);
      assert.equal(await s.message(CHAT, { key, run: key }), undefined, key);
    }
    assert.equal(s.seen.length, 0, 'his memory was not even asked');
  },
  async 'the built-in search is never the end' (t, o) {
    const s = await setup(t, o);
    const r = await s.tool(text('{"results":[]}'), { name: 'memory_search', args: { query: 'Pereprava where to watch' } });
    assert.ok(r.result.content[1].text.includes(FILM.line));
    assert.match(r.result.content[1].text, /not his chats, his mail or his cards.*graph-tools ask/);
    const none = await s.tool(text('{"results":[]}'), { name: 'memory_search', args: { query: 'something else' } });
    assert.match(none.result.content[1].text, /^\[memory_search sees only/);
  },
  async 'a call inside another tool is left alone and told under the outer one' (t, o) {
    const s = await setup(t, o);
    assert.equal(await s.tool(text('{"results":[]}'), { name: 'memory_search', args: { query: 'Pereprava' }, id: 'tool_call:call_9:memory_search:1' }), undefined);
    const r = await s.tool(text('{"found":0}'), { args: { code: 'return q' } });
    assert.ok(r.result.content[1].text.includes(FILM.line));
    assert.match(r.result.content[1].text, /graph-tools ask before/);
    assert.equal(await s.tool(text('next')), undefined, 'only under the call it was made in');
  },
  async 'memory away: the answer stays as it was' (t, o) {
    const s = await setup(t, { ...o, url: 'http://127.0.0.1:1' });
    assert.equal(await s.tool(text(CHAT)), undefined);
    assert.equal(await s.tool(text(CHAT), { name: 'memory_search', args: { query: 'x' } }), undefined);
    assert.equal(await s.message(CHAT), undefined);
    assert.equal(await s.tool(undefined), undefined);
    assert.equal(await s.tool({ content: [{ type: 'image', data: '', mimeType: 'image/png' }] }), undefined);
  },
};
for (const [name, guard] of Object.entries(guards)) test(name, (t) => guard(t, {}));

test('the gateway being away leaves the answer as it was', async () => {
  const p = await loadPlugin(fs.readFileSync(PLUGIN, 'utf8'), 1);
  assert.equal(await p.middleware({ toolCallId: 'c', toolName: 'exec', args: {}, result: text(CHAT) }, { sessionKey: MINE, runId: 'r' }), undefined);
  assert.equal(await p.message({ prompt: CHAT }, { sessionKey: MINE, runId: 'r' }), undefined);
});

test('the manifest declares the middleware: OpenClaw refuses it otherwise', () => {
  const m = JSON.parse(fs.readFileSync(path.join(path.dirname(PLUGIN), 'openclaw.plugin.json'), 'utf8'));
  assert.deepEqual(m.contracts.agentToolResultMiddleware, ['openclaw', 'codex']);
});

const MUTANTS = [
  ['every chat of his starts with his life these days', 'plugin', 'if (now) for (const id of now.ids) run(ctx).told.add(id);', ''],
  ['every chat of his starts with his life these days', 'plugin', 'return lives.get(ctx.sessionKey) || null;', 'return [...lives.values()].pop() || null;'],
  ['every chat of his starts with his life these days', 'known', "async now ({ sessionKey = '' } = {}) {\n    if (!this.graphs?.enabled || !this.owners(sessionKey)) return { ok: false };", "async now ({ sessionKey = '' } = {}) {"],
  ['only in his own chats', 'known', 'Number(chat.user_id) === OWNER_ID', 'true'],
  ['only in his own chats', 'known', 'if (!key || SHARED_KEY.test(key)) return false;', ''],
  ['only in his own chats', 'known', "|| !this.owners(sessionKey)) return { ok: false };\n    if (typeof text", ") return { ok: false };\n    if (typeof text"],
  ['a name in what a tool read is told under it, its own words untouched', 'plugin', "content: [...content, { type: 'text', text: block }]", "content: [{ type: 'text', text: block }]"],
  ['a card is told once in a run', 'plugin', 'for (const c of cards) told.add(c.id);', ''],
  ['the built-in search is never the end', 'plugin', 'name === SEARCH || within.length > 0', 'false'],
  ['a call inside another tool is left alone and told under the outer one', 'plugin', "startsWith('tool_call:')", "startsWith('never:')"],
  ['memory away: the answer stays as it was', 'known', 'return { ok: false };\n    }\n  }', "return { ok: true, cards: [{ id: 'x', line: 'made up' }] };\n    }\n  }"],
];
for (const [guard, which, from, to] of MUTANTS) {
  test(`mutant: ${guard} (${from.slice(0, 40)}…)`, async (t) => {
    const source = fs.readFileSync(which === 'known' ? KNOWN : PLUGIN, 'utf8');
    assert.equal(source.split(from).length, 2, `the mutant's text is there once: ${from}`);
    await assert.rejects(guards[guard](t, { [which]: source.replace(from, to) }), `the guard "${guard}" fails with the rule broken`);
  });
}
