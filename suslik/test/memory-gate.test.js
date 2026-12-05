// SPDX-License-Identifier: AGPL-3.0-only
// The gate on the bot's writes to the owner's memory (src/memory-gate.js, the suslik-cards plugin's hook): every
// fact with its source, a sensitive one only after his Save on a card. Each rule is a guard; the mutants at the end
// break one rule in a copy of src/ and its guard must then fail. All facts and chats are invented.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import { fileURLToPath, pathToFileURL } from 'node:url';
import * as DB from '../src/db.js';
import * as CARDS from '../src/cards.js';
import * as GATE from '../src/memory-gate.js';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const T = 1_800_000_000;
const W = 'graphiti__add_memory';
const FACTS = 'Ada Sample moved to Brenwal in February 2016\nAda Sample works at Kestrel Labs';

/** A store with two chats and a gate whose model says `verdict` (true: sensitive, false: not, null: no answer). */
function setup (m, { verdict = true } = {}) {
  const store = new m.Store(m.openDb(':memory:'));
  store.db.exec(m.CARDS_SCHEMA);
  const chat = store.createChat({ sessionKey: 'agent:main:suslik:memory', title: 'Memory' });
  const other = store.createChat({ sessionKey: 'agent:main:suslik:other', title: 'Other' });
  let n = 0;
  const card = (chatId, { text = FACTS, option = 'save', edited = null, at = T - 60, state = 'answered', options = null } = {}) => {
    const id = `c_test${++n}`;
    const spec = { kind: 'buttons', title: 'Save to memory?', text, options: options || [{ id: 'save', label: 'Save' }, { id: 'edit', label: 'Edit' }, { id: 'skip', label: 'Skip' }] };
    const answer = state === 'answered' ? { action: 'option', option, at, ...(edited ? { text: edited } : {}) } : null;
    store.db.prepare('INSERT INTO cards (id, chat_id, user_id, spec, state, answer, created_at) VALUES (?, ?, 1, ?, ?, ?, ?)')
      .run(id, chatId, JSON.stringify(spec), state, answer ? JSON.stringify(answer) : '', at - 30);
    return id;
  };
  const judged = [];
  const gate = new m.MemoryGate({ store, now: () => T, judge: async (t) => { judged.push(t); return verdict; } });
  const write = (body, { source = 'his message in this chat, 2026-12-04', key = chat.session_key, tool = W } = {}) =>
    gate.claim({ sessionKey: key, toolName: tool, params: { name: 'n', episode_body: body, source_description: source } });
  return { store, chat, other, card, gate, write, judged };
}

const MODS = { ...DB, ...CARDS, ...GATE };

export const guards = {
  async 'every write names its source' (m) {
    const s = setup(m, { verdict: false });
    for (const source of ['', '  ', 'x']) {
      const r = await s.write('A colleague likes jazz', { source });
      assert.equal(r.ok, false);
      assert.match(r.reason, /source/);
    }
    assert.equal((await s.write('A colleague likes jazz')).ok, true);
  },
  async 'a sensitive fact needs his save' (m) {
    const s = setup(m, { verdict: true });
    const r = await s.write(FACTS);
    assert.equal(r.ok, false);
    assert.match(r.reason, /sensitive/);
    assert.match(r.reason, /"save"/);
  },
  async 'no judgement counts as sensitive' (m) {
    const s = setup(m, { verdict: null });
    assert.equal((await s.write('A colleague likes jazz')).ok, false);
    const t = setup(m, { verdict: true });
    t.gate.judge = async () => { throw new Error('model down'); };
    assert.equal((await t.write('A colleague likes jazz')).ok, false);
  },
  async 'a plain fact goes in without a card' (m) {
    const s = setup(m, { verdict: false });
    assert.deepEqual(await s.write('A colleague likes jazz'), { ok: true, via: 'not sensitive' });
  },
  async 'his saved card approves its lines, once' (m) {
    const s = setup(m, { verdict: true });
    const id = s.card(s.chat.id);
    assert.equal((await s.write('- Ada Sample works at Kestrel Labs')).ok, true, 'one approved line');
    assert.equal((await s.write(FACTS)).ok, false, 'that line is used up');
    assert.equal((await s.write('Ada Sample moved to Brenwal in February 2016')).ok, true, 'the other line');
    assert.equal((await s.write('Ada Sample moved to Brenwal in February 2016')).ok, false, 'not twice');
    assert.equal(s.judged.length, 2, 'refused writes were judged; approved ones were not');
    void id;
  },
  async 'only what the card shows is approved' (m) {
    const s = setup(m, { verdict: true });
    s.card(s.chat.id);
    assert.equal((await s.write(`${FACTS}\nAda Sample plans to change jobs`)).ok, false);
  },
  async 'only the save option approves' (m) {
    const s = setup(m, { verdict: true });
    s.card(s.chat.id, { option: 'skip' });
    s.card(s.chat.id, { option: 'edit' });
    s.card(s.chat.id, { state: 'open' });
    s.card(s.chat.id, { options: [{ id: 'yes', label: 'Save' }] , option: 'yes' });
    assert.equal((await s.write(FACTS)).ok, false);
  },
  async 'his edit is what he approved' (m) {
    const s = setup(m, { verdict: true });
    s.card(s.chat.id, { edited: 'Ada Sample moved to Brenwal in March 2016' });
    assert.equal((await s.write('Ada Sample moved to Brenwal in February 2016')).ok, false);
    assert.equal((await s.write('Ada Sample moved to Brenwal in March 2016')).ok, true);
  },
  async 'an old approval does not count' (m) {
    const s = setup(m, { verdict: true });
    s.card(s.chat.id, { at: T - m.APPROVAL_TTL_S - 10 });
    assert.equal((await s.write(FACTS)).ok, false);
  },
  async 'another chat\'s card does not approve' (m) {
    const s = setup(m, { verdict: true });
    s.card(s.other.id);
    assert.equal((await s.write(FACTS)).ok, false);
    assert.equal((await s.write(FACTS, { key: 'agent:main:telegram:dm' })).ok, false, 'no Suslik chat: no card');
  },
  async 'only memory writes are gated' (m) {
    const s = setup(m, { verdict: true });
    assert.equal((await s.write(FACTS, { tool: 'graphiti__search_memory_facts', source: '' })).ok, true);
  },
};

for (const [name, g] of Object.entries(guards)) test(`guard: ${name}`, () => g(MODS));

test('the model\'s judgement: its JSON answer, cached; no model means unknown', async () => {
  const store = new DB.Store(DB.openDb(':memory:'));
  let calls = 0;
  const fetch = async (url, init) => {
    calls++;
    const body = JSON.parse(init.body);
    assert.match(body.system, /residence/);
    const text = body.messages[0].content.includes('jazz') ? '{"sensitive": false}' : '{"sensitive": true}';
    return { ok: true, status: 200, text: async () => JSON.stringify({ content: [{ type: 'text', text }], usage: {} }) };
  };
  const ai = { anthropicKey: 'k', claudeTokenDb: '', namingModel: 'm' };
  const gate = new GATE.MemoryGate({ store, config: { ai }, fetch });
  assert.equal(await gate.sensitive('A colleague likes jazz'), false);
  assert.equal(await gate.sensitive('A colleague likes jazz'), false);
  assert.equal(await gate.sensitive('He owes back taxes'), true);
  assert.equal(calls, 2, 'cached per text');
  const none = new GATE.MemoryGate({ store, config: { ai: { claudeTokenDb: '' } }, fetch });
  assert.equal(await none.sensitive('anything'), null);
});

// ── the plugin's hook ────────────────────────────────────────────────────────────────────────────
async function loadPlugin (port, tokenValue) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-plugin-mem-'));
  const sdk = path.join(dir, 'node_modules', 'openclaw');
  fs.mkdirSync(sdk, { recursive: true });
  fs.writeFileSync(path.join(sdk, 'package.json'), JSON.stringify({ name: 'openclaw', type: 'module', exports: { './plugin-sdk/plugin-entry': './plugin-entry.js' } }));
  fs.writeFileSync(path.join(sdk, 'plugin-entry.js'), 'export const definePluginEntry = (e) => e;\n');
  fs.copyFileSync(new URL('../openclaw-plugin/suslik-cards/index.js', import.meta.url), path.join(dir, 'index.js'));
  fs.writeFileSync(path.join(dir, 'package.json'), JSON.stringify({ type: 'module' }));
  fs.writeFileSync(path.join(dir, 'token'), tokenValue);
  process.env.SUSLIK_CARDS_URL = `http://127.0.0.1:${port}`;
  process.env.SUSLIK_NOTIFY_TOKEN_FILE = path.join(dir, 'token');
  const entry = (await import(`${pathToFileURL(path.join(dir, 'index.js')).href}?${Date.now()}`)).default;
  const hooks = [];
  entry.register({ registerTool () {}, registerInteractiveHandler () {}, on (name, fn) { if (name === 'before_tool_call') hooks.push(fn); } });
  return async (event, ctx) => {
    for (const h of hooks) { const r = await h(event, ctx); if (r) return r; }
    return undefined;
  };
}

test('the plugin claims every memory write with the gateway and blocks what it refuses; fails closed', async (t) => {
  const seen = [];
  const srv = http.createServer((req, res) => {
    let b = '';
    req.on('data', (c) => { b += c; });
    req.on('end', () => {
      const j = JSON.parse(b);
      seen.push({ url: req.url, auth: req.headers.authorization, ...j });
      res.setHeader('content-type', 'application/json');
      res.end(JSON.stringify(j.params.episode_body === 'ok' ? { ok: true } : { ok: false, reason: 'Not saved: ask him first.' }));
    });
  });
  await new Promise((r) => srv.listen(0, '127.0.0.1', r));
  t.after(() => srv.close());
  const hook = await loadPlugin(srv.address().port, 'tok');
  assert.equal(await hook({ toolName: W, params: { episode_body: 'ok' } }, { sessionKey: 's1' }), undefined);
  const r = await hook({ toolName: W, params: { episode_body: 'secret' } }, { sessionKey: 's1' });
  assert.deepEqual(r, { block: true, blockReason: 'Not saved: ask him first.' });
  assert.equal(await hook({ toolName: 'graphiti__search_memory_facts', params: {} }, { sessionKey: 's1' }), undefined);
  assert.equal(seen.length, 2);
  assert.deepEqual([seen[0].url, seen[0].auth, seen[0].sessionKey, seen[0].toolName], ['/internal/memory/claim', 'Bearer tok', 's1', W]);
  const down = await loadPlugin(1, 'tok');
  const d = await down({ toolName: W, params: { episode_body: 'ok' } }, { sessionKey: 's1' });
  assert.equal(d?.block, true);
  assert.match(d.blockReason, /unreachable/);
});

// ── mutants ──────────────────────────────────────────────────────────────────────────────────────
const G = 'memory-gate.js';
const MUTANTS = [
  ['every write names its source', "if (source.length < MIN_SOURCE) {", 'if (false) {'],
  ['a sensitive fact needs his save', "if (sensitive === false) return { ok: true, via: 'not sensitive' };", "return { ok: true, via: 'not sensitive' };"],
  ['no judgement counts as sensitive', 'if (sensitive === false)', 'if (sensitive !== true)'],
  ['a plain fact goes in without a card', "if (sensitive === false) return { ok: true, via: 'not sensitive' };", ''],
  ['his saved card approves its lines, once', '&& !want.some((l) => this.used(a.id, l))', ''],
  ['only what the card shows is approved', 'want.every((l) => a.lines.has(l))', 'want.some((l) => a.lines.has(l))'],
  ['only the save option approves', "answer.option !== save.id) return null;", 'false) return null;'],
  ['only the save option approves', 'const SAVE_ID_RE = /^save(?:$|[:_.-])/i;', 'const SAVE_ID_RE = /./;'],
  ['his edit is what he approved', 'return answer.text || card.text', 'return card.text'],
  ['an old approval does not count', "if (text == null || !(Number(answer.at) >= since)) continue;", 'if (text == null) continue;'],
  ['another chat\'s card does not approve', "WHERE chat_id = ? AND state = 'answered'", "WHERE (chat_id = ? OR 1) AND state = 'answered'"],
  ['only memory writes are gated', "if (!WRITE_TOOLS.has(String(toolName))) return { ok: true, via: 'not a memory write' };", ''],
];

for (const [guard, from, to] of MUTANTS) {
  test(`mutant: ${guard} (${from.slice(0, 40)}…)`, async () => {
    assert.ok(guards[guard], `no guard named ${guard}`);
    const dir = fs.mkdtempSync(path.join(PKG, '.mutant-'));
    try {
      fs.cpSync(path.join(PKG, 'src'), path.join(dir, 'src'), { recursive: true });
      const f = path.join(dir, 'src', G);
      const text = fs.readFileSync(f, 'utf8');
      assert.equal(text.split(from).length, 2, `the mutant's text is in src/${G} once: ${from}`);
      fs.writeFileSync(f, text.replace(from, to));
      const url = (x) => pathToFileURL(path.join(dir, 'src', x)).href;
      const mods = { ...(await import(url('db.js'))), ...(await import(url('cards.js'))), ...(await import(url(G))) };
      await assert.rejects(Promise.resolve().then(() => guards[guard](mods)), `the guard "${guard}" fails with the rule broken`);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
}
